"""The reader of a sandbox's log, fuzzed (item 7 of the testing-methods brief).

What OpenShell's sandbox refused is read from the sandbox's own log, one line at a time, and
the log is not the harness's. Hypothesis draws the log (lines in the form the sandbox writes,
with every field drawn, among lines that are no denial), and a law written in this file, apart
from the reader's code, says what must be read from it:

- a line in the sandbox's form is a denial, with the time, the executable, the host, the port
  and the reason it names, in the order the lines come;
- a line of that form whose time is no time a clock keeps is none: it is passed over;
- any other line is none.

And never, for any text, does the reader raise.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import NamedTuple

from hypothesis import example, given, settings
from hypothesis import strategies as st

from assay.eval.sandbox.base import EgressDenial
from assay.eval.sandbox.openshell_inside import denials_in


class _Said(NamedTuple):
    """What one line of the log says, in the sandbox's form."""

    when: str
    verb: str
    tool: str
    # The executable and its pid as the line holds them, before the host; nothing for none.
    binary: str
    host: str
    port: str
    policy: str
    reason: str


_DIGITS = st.from_regex(r"[0-9]{1,20}(\.[0-9]{1,6})?", fullmatch=True)
_WORD = st.from_regex(r"[A-Za-z_][A-Za-z0-9_]{0,5}", fullmatch=True)
_NAME = st.from_regex(r"[A-Za-z0-9._-]{1,10}", fullmatch=True)
_TAG = st.one_of(st.just(""), st.from_regex(r"[a-z_ ]{1,8}", fullmatch=True))
_SAID = st.builds(
    _Said,
    _DIGITS,
    st.sampled_from(["OPEN", "REFUSE"]),
    _WORD,
    st.builds(lambda word: f"{word}(7) -> ", _WORD) | st.just(""),
    _NAME,
    st.from_regex(r"[0-9]{1,4}", fullmatch=True) | st.just(""),
    _TAG,
    _TAG,
)


def _line(said: _Said) -> str:
    """The line the sandbox writes for what ``said`` holds."""
    line = f"[{said.when}] [sandbox] [OCSF ] [ocsf] NET:{said.verb} [{said.tool}] DENIED "
    line += f"{said.binary}{said.host}"
    if said.port:
        line += f":{said.port}"
    if said.policy:
        line += f" [policy:{said.policy}]"
    if said.reason:
        line += f" [reason:{said.reason}]"
    return line


def _denial(said: _Said) -> EgressDenial | None:
    """The denial such a line is, or None where its time is no time a clock keeps."""
    try:
        when = datetime.fromtimestamp(float(said.when), tz=UTC)
    except (OSError, OverflowError, ValueError):
        return None
    return EgressDenial(
        time=when,
        host=said.host,
        port=int(said.port or 0),
        reason=said.reason,
        binary=said.binary.split("(", 1)[0],
    )


# A line that is no denial. None starts with a bracket, so none can be in the sandbox's form.
_NOISE = st.text(alphabet="[]0-9a-zA-Z :()>-.\\/\t", max_size=24).map(
    lambda text: text if text[:1] != "[" else "~" + text[1:]
)
_LOG = st.lists(st.one_of(_SAID, _NOISE), max_size=6)

# A time as long as it likes, in a line otherwise in the form.
_LONG = st.builds(
    lambda digits: _Said("9" * digits, "OPEN", "curl", "curl(7) -> ", "example.com", "443", "", ""),
    st.integers(1, 400),
)
# A line in the form with one character taken out.
_BROKEN = st.builds(
    lambda line, at: line[:at] + line[at + 1 :], st.builds(_line, _SAID), st.integers(0, 200)
)
_ANY = st.lists(st.one_of(st.text(max_size=300), st.builds(_line, _LONG), _BROKEN), max_size=5)


@settings(max_examples=200, deadline=None)
# Times no clock keeps: the one too large for the platform's, and the one in year 10000.
@example(entries=[_Said("9" * 20, "OPEN", "curl", "curl(7) -> ", "example.com", "443", "", "")])
@example(entries=[_Said("253402300800", "REFUSE", "sh", "", "10.0.0.1", "", "policy", "r")])
# Two denials as the sandbox writes them, about a line that is none.
@example(
    entries=[
        _Said("1765010000", "OPEN", "curl", "", "example.com", "443", "", ""),
        _Said("1765010000.5", "REFUSE", "sh", "sh(12) -> ", "10.0.0.1", "", "policy", "no route"),
        "[sandbox] a line in brackets, but no time",
    ]
)
@given(entries=_LOG)
def test_the_log_s_denials_are_read_as_its_lines_say_them(entries: list[_Said | str]) -> None:
    log = "\n".join(_line(entry) if isinstance(entry, _Said) else entry for entry in entries)
    expected = tuple(
        denial
        for entry in entries
        if isinstance(entry, _Said) and (denial := _denial(entry)) is not None
    )
    assert denials_in(log) == expected, log


@settings(max_examples=200, deadline=None)
@example(pieces=["[" + "9" * 400 + "] [sandbox] [OCSF ] [ocsf] NET:OPEN [c] DENIED h:1"])
@given(pieces=_ANY)
def test_any_text_is_read_without_raising(pieces: list[str]) -> None:
    found = denials_in("\n".join(pieces))
    assert isinstance(found, tuple)
