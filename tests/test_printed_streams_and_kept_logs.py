"""What a killed run's streams become, and what a kept run's log is stored as.

A ``docker run`` over its time box is killed, and the :class:`RunnerTimeout` it raises
carries what the command had written to each of its streams, joined with one newline
between them: a stream of bytes is decoded the way the runners decode them, where a byte
that is not UTF-8 becomes U+FFFD; a stream that is already text is kept as the text it is,
never decoded again; a stream the process wrote nothing to is left out. The
:class:`RunnerTimeout` a timed-out ``docker cp`` raises carries what the run had printed,
joined the same way. And :func:`assay.collect.runlog.keep` stores a run's log as one blob:
scrubbed text encoded as UTF-8, where a character the codec cannot carry is replaced —
never a crash that would lose the whole run's log.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from test_decision_logs import _blob, _stored
from test_docker import IMAGE, TIMEOUT, TREE, FakeProcess, raised

from assay.catalog.store import FileCatalog
from assay.collect.runlog import RunLog
from assay.collect.validation import RunnerTimeout
from assay.docker import DockerTestRunner

REPORT_PATH = "/tmp/junit.xml"
CMD = ("/bin/sh", "-c", "make test")


def test_what_a_killed_run_wrote_is_joined_from_both_streams_with_bad_bytes_replaced() -> None:
    """A run over its time box carries each stream decoded with the replacement character —
    a byte that is not UTF-8 becomes U+FFFD — the two joined with the newline between."""
    over = subprocess.TimeoutExpired(
        "docker run", 420.0, output=b"progress \xff dots", stderr=b"a \xfe warning"
    )
    fake = FakeProcess([over, (0, "", ""), (0, "", "")])

    error = raised(
        lambda: DockerTestRunner(process=fake).run(IMAGE, TREE, CMD, TIMEOUT), RunnerTimeout
    )

    assert isinstance(error, RunnerTimeout)
    assert error.output == "progress \ufffd dots\na \ufffd warning", error.output


def test_what_a_killed_run_wrote_is_kept_as_it_is_when_a_stream_is_already_text() -> None:
    """A stream a runner handed back as text is not decoded again: it goes into the carried
    output as the text it is, and a stream the process wrote nothing to is left out."""
    over = subprocess.TimeoutExpired("docker run", 420.0, output="progress dots\n", stderr=None)
    fake = FakeProcess([over, (0, "", ""), (0, "", "")])

    error = raised(
        lambda: DockerTestRunner(process=fake).run(IMAGE, TREE, CMD, TIMEOUT), RunnerTimeout
    )

    assert isinstance(error, RunnerTimeout)
    assert error.output == "progress dots\n", error.output


def test_a_copy_over_its_box_carries_what_the_run_printed_joined_by_a_newline() -> None:
    """A ``docker cp`` that runs over its own time box raises the timeout carrying what the
    run had printed on its two streams, with the one newline between them."""
    process = FakeProcess(
        [(0, "noise", "warnings"), subprocess.TimeoutExpired("docker cp", 60.0), (0, "", "")]
    )

    error = raised(
        lambda: DockerTestRunner(process=process).run(
            IMAGE, TREE, CMD, TIMEOUT, report_path=REPORT_PATH
        ),
        RunnerTimeout,
    )

    assert isinstance(error, RunnerTimeout)
    assert error.output == "noise\nwarnings", error.output


def test_a_log_holding_a_character_the_codec_cannot_carry_is_kept_with_it_replaced(
    tmp_path: Path,
) -> None:
    """A run's output is a str, and a str can hold a lone surrogate (a path decoded with
    surrogateescape reads as one): the log is kept anyway, the broken character become
    ``?``, the rest of the log standing as it was."""
    with FileCatalog(tmp_path / "catalog") as catalog:
        kept = _stored(catalog, RunLog("B", 1, 1, "broken \udcff run\n"))
        stored = _blob(catalog, kept)

    assert stored == b"broken ? run\n", stored
    assert kept.cut == 0
