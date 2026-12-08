"""What must hold of every reply the usage readers read, held over what Hypothesis draws.

Item 5 of the testing-methods brief. ``test_eval_gateway.py`` pins the gateway's readers on
streams written by hand. Here the reply is whatever Hypothesis draws, cut where it draws,
and fed in the chunks it draws:

- the usage of a JSON reply is what is in it: other keys and the whitespace change nothing,
  no usage is none, and one count that is not a count voids the usage rather than that
  count (unknown is not zero);
- an SSE stream reads the same however its bytes are split, with LF or CRLF, and whatever
  lines that are not events are put among its own;
- an Anthropic stream is a usage only once its ``message_stop`` has passed: cut anywhere
  before that, it is unknown and not measured (the bug #74 fixed, back, breaks this law);
- an OpenAI stream keeps the last usage it was sent, cut or whole;
- the meter sums what it is given in any order, and a reply with no usage leaves the sum
  and says so.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

from hypothesis import given, settings
from hypothesis import strategies as st

from assay.eval.gateway import SseUsageReader, TokenUsage, UsageMeter, usage_in_json, usage_tap

_COUNT = st.integers(min_value=0, max_value=10**6)


def _anthropic(
    drawn: tuple[int, int, bool, int, bool, int, bool],
) -> tuple[dict[str, int], TokenUsage]:
    """A usage as Anthropic writes it (the output side and the caches may be left out), and
    what it comes to: what is left out is zero."""
    tokens, out, says_out, made, says_made, read, says_read = drawn
    said = {"input_tokens": tokens}
    for name, count, said_so in (
        ("output_tokens", out, says_out),
        ("cache_creation_input_tokens", made, says_made),
        ("cache_read_input_tokens", read, says_read),
    ):
        if said_so:
            said[name] = count
    return said, TokenUsage(
        tokens, out if says_out else 0, made if says_made else 0, read if says_read else 0
    )


# A reply: the credential's shape, the usage as its upstream writes it, and what it comes to.
_ANTHROPIC = st.tuples(
    _COUNT, _COUNT, st.booleans(), _COUNT, st.booleans(), _COUNT, st.booleans()
).map(_anthropic)
_OPENAI = st.tuples(_COUNT, _COUNT).map(
    lambda drawn: (
        {"prompt_tokens": drawn[0], "completion_tokens": drawn[1]},
        TokenUsage(drawn[0], drawn[1]),
    )
)
_REPLY = st.one_of(
    st.tuples(st.just("anthropic"), _ANTHROPIC), st.tuples(st.just("openai"), _OPENAI)
)
_REQUIRED = {"anthropic": ("input_tokens",), "openai": ("prompt_tokens", "completion_tokens")}
_NOT_A_COUNT = st.sampled_from([-1, 1.5, True, False, "5", None, [1], {"a": 1}])


@given(
    reply=_REPLY,
    other=st.dictionaries(
        st.text(alphabet="abcdefgh-", min_size=1, max_size=6), st.integers(-5, 5), max_size=4
    ),
    indent=st.none() | st.integers(0, 4),
)
def test_the_usage_of_a_json_reply_is_what_is_in_it_and_nothing_else_changes_it(
    reply: tuple[str, tuple[dict[str, int], TokenUsage]],
    other: dict[str, int],
    indent: int | None,
) -> None:
    shape, (said, expected) = reply
    body = json.dumps({"usage": said, "id": "msg_1", "model": "m", **other}, indent=indent)
    assert usage_in_json(shape, body.encode("utf-8")) == expected
    # What the reader does not look for is not read: keys it has never heard of.
    with_more = {
        **said,
        "cache_creation": {"ephemeral_5m_input_tokens": 3},
        "server_tool_use": None,
    }
    again = json.dumps({"usage": with_more}).encode("utf-8")
    assert usage_in_json(shape, again) == expected


@given(reply=_REPLY, bad=_NOT_A_COUNT)
def test_one_count_that_is_not_a_count_voids_the_usage_and_not_that_count(
    reply: tuple[str, tuple[dict[str, int], TokenUsage]], bad: object
) -> None:
    shape, (said, _) = reply
    for name in said:
        broken = json.dumps({"usage": {**said, name: bad}}).encode("utf-8")
        assert usage_in_json(shape, broken) is None
    # A count the upstream has to give, and does not: the same, none.
    for name in _REQUIRED[shape]:
        lacking = {key: value for key, value in said.items() if key != name}
        absent = json.dumps({"usage": lacking}).encode("utf-8")
        assert usage_in_json(shape, absent) is None


@given(
    body=st.sampled_from(
        [
            b"",
            b"null",
            b"[]",
            b"{}",
            b"{",
            b'{"usage": 5}',
            b'{"usage": [1, 2]}',
            b'{"usage": "x"}',
            b'{"usage": null}',
            b'{"result": {"usage": {"input_tokens": 3}}}',
        ]
    )
    | st.binary(max_size=40)
)
def test_a_reply_with_no_usage_to_read_gives_none(body: bytes) -> None:
    assert usage_in_json("anthropic", body) is None
    assert usage_in_json("openai", body) is None


def _sse(*lines: bytes) -> bytes:
    return b"\n".join(lines) + b"\n"


def _event(**fields: object) -> bytes:
    return b"data: " + json.dumps(fields).encode("utf-8")


# Lines a stream may carry that say nothing of the usage.
_NOTHING = st.sampled_from(
    [
        b"",
        b": keep-alive",
        b"event: content_block_delta",
        b"event: message_start",
        b'data: {"type": "content_block_delta", "delta": {"text": "hi"}}',
        b"data: [1, 2]",
        b'data: "a string"',
        b"data: not json",
        b"id: 3",
    ]
)
_STOP = _event(type="message_stop")


@st.composite
def _anthropic_stream(draw: st.DrawFn) -> tuple[list[bytes], TokenUsage | None]:
    """An Anthropic stream, line by line, and what its usage comes to once it is whole. The
    input side is in ``message_start`` (which may be missing, or say no usage: then nothing
    is known); each ``message_delta`` carries the output total so far; noise is put between."""
    start = draw(st.none() | _ANTHROPIC | st.just({"input_tokens": "many"}))
    lines = [draw(_NOTHING)]
    known = None
    if isinstance(start, tuple):
        said, usage = start
        lines.append(_event(type="message_start", message={"id": "msg_1", "usage": said}))
        known = usage
    elif isinstance(start, dict):
        lines.append(_event(type="message_start", message={"id": "msg_1", "usage": start}))
    else:
        lines.append(_event(type="message_start", message={"id": "msg_1"}))
    out = known.output_tokens if known is not None else 0
    for more in draw(st.lists(_COUNT, max_size=4)):
        lines.append(draw(_NOTHING))
        lines.append(
            _event(
                type="message_delta",
                delta={"stop_reason": "end_turn"},
                usage={"output_tokens": more},
            )
        )
        out = max(out, more)
    lines.append(draw(_NOTHING))
    lines.append(_STOP)
    return lines, None if known is None else TokenUsage(
        known.input_tokens, out, known.cache_creation_tokens, known.cache_read_tokens
    )


def _read(shape: str, chunks: Sequence[bytes]) -> TokenUsage | None:
    reader = SseUsageReader(shape)
    for chunk in chunks:
        reader.feed(chunk)
    return reader.finish()


def _cuts_in(stream: bytes, cuts: Sequence[int]) -> list[bytes]:
    pieces, at = [], 0
    for cut in sorted(set(cuts)):
        if at <= cut <= len(stream):
            pieces.append(stream[at:cut])
            at = cut
    pieces.append(stream[at:])
    return pieces


@settings(max_examples=150)
@given(
    stream=_anthropic_stream(),
    crlf=st.booleans(),
    cuts=st.lists(st.integers(0, 4000), max_size=6),
)
def test_an_sse_stream_reads_the_same_however_its_bytes_are_split(
    stream: tuple[list[bytes], TokenUsage | None], crlf: bool, cuts: list[int]
) -> None:
    lines, expected = stream
    whole = (b"\r\n" if crlf else b"\n").join(lines) + (b"\r\n" if crlf else b"\n")
    assert _read("anthropic", [whole]) == expected
    assert _read("anthropic", _cuts_in(whole, cuts)) == expected
    assert _read("anthropic", [bytes([byte]) for byte in whole]) == expected


@settings(max_examples=200)
@given(
    stream=_anthropic_stream(),
    cut=st.floats(0.0, 1.0),
    before=st.lists(st.floats(0.0, 1.0), max_size=4),
)
def test_an_anthropic_stream_cut_before_its_end_event_is_unknown_and_not_measured(
    stream: tuple[list[bytes], TokenUsage | None],
    cut: float,
    before: list[float],
) -> None:
    # #74: a stream that ends before its message_stop spent more than it says. It is a gap
    # in the total and never a count: not its input side, nor the placeholder output it
    # came with. Once the end event has passed, it is what it says.
    lines, expected = stream
    whole = _sse(*lines)
    at = int(cut * len(whole))
    left = whole[:at]
    pieces = _cuts_in(left, [int(share * at) for share in before])
    got = _read("anthropic", pieces)
    if at < whole.index(_STOP) + len(_STOP):
        assert got is None
    else:
        assert got == expected


@settings(max_examples=150)
@given(
    sent=st.lists(st.none() | st.just({"prompt_tokens": "many"}) | _OPENAI, max_size=6),
    cut=st.floats(0.0, 1.0),
    before=st.lists(st.floats(0.0, 1.0), max_size=4),
)
def test_an_openai_stream_keeps_the_last_usage_it_was_sent(
    sent: list[tuple[dict[str, int], TokenUsage] | dict[str, str] | None],
    cut: float,
    before: list[float],
) -> None:
    # Each chunk carries a usage that is whole, so the stream is one wherever it is cut:
    # the last chunk that has passed, and has a usage that can be read, is the one kept.
    whole = _sse()
    readable: list[tuple[int, TokenUsage]] = []
    for usage in sent:
        chunk: dict[str, object] = {"id": "chatcmpl-1", "choices": [{"delta": {"content": "x"}}]}
        if isinstance(usage, tuple):
            chunk["usage"] = usage[0]
        elif usage is not None:
            chunk["usage"] = usage
        whole += _event(**chunk) + b"\n"
        if isinstance(usage, tuple):
            readable.append((len(whole) - 1, usage[1]))
    at = int(cut * len(whole))
    expected = next((usage for end, usage in reversed(readable) if end <= at), None)
    left = whole[:at]
    pieces = _cuts_in(left, [int(share * at) for share in before])
    assert _read("openai", pieces) == expected


@given(
    kind=st.sampled_from(
        [
            "text/event-stream",
            "TEXT/EVENT-STREAM",
            "text/event-stream; charset=utf-8",
            " application/json ",
            "application/json; charset=utf-8",
            "application/problem+json",
            "application/vnd.api+json",
            "text/plain",
            "application/octet-stream",
            "text/event-streams",
            "",
        ]
    ),
    reply=_REPLY,
    noise=st.binary(max_size=32),
)
def test_the_tap_is_chosen_by_what_the_upstream_says_the_reply_is(
    kind: str,
    reply: tuple[str, tuple[dict[str, int], TokenUsage]],
    noise: bytes,
) -> None:
    shape, (said, expected) = reply
    tap = usage_tap(shape, kind)
    base = kind.split(";", 1)[0].strip().lower()
    if base == "text/event-stream":
        assert isinstance(tap, SseUsageReader)
    elif base == "application/json" or base.endswith("+json"):
        tap.feed(json.dumps({"usage": said}).encode("utf-8"))
        assert tap.finish() == expected
    else:
        # Nothing reads a usage out of this, and feeding it is harmless.
        tap.feed(noise)
        assert tap.finish() is None


@given(responses=st.lists(st.none() | _ANTHROPIC | _OPENAI, max_size=10))
def test_the_meter_sums_what_it_is_given_in_any_order_and_says_what_it_could_not_read(
    responses: list[tuple[dict[str, int], TokenUsage] | None],
) -> None:
    usages = [None if one is None else one[1] for one in responses]

    def metered(order: Sequence[TokenUsage | None]) -> UsageMeter:
        meter = UsageMeter()
        for usage in order:
            meter.record(usage)
        return meter

    total = TokenUsage(
        sum(usage.input_tokens for usage in usages if usage is not None),
        sum(usage.output_tokens for usage in usages if usage is not None),
        sum(usage.cache_creation_tokens for usage in usages if usage is not None),
        sum(usage.cache_read_tokens for usage in usages if usage is not None),
    )
    forwards, backwards = metered(usages), metered(usages[::-1])
    assert forwards.tokens == backwards.tokens == total
    unknown = None in usages
    assert forwards.unknown == backwards.unknown == unknown
    # A reply with no usage leaves the sum as it was.
    before = UsageMeter()
    for usage in usages:
        before.record(usage)
        was = before.tokens
        before.record(None)
        assert before.tokens == was
