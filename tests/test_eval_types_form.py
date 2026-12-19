"""The canonical form of a config's values, from which a config's hash and an arm's fingerprint
are taken. Each value is one JSON thing or the value is refused naming its type; a duration is
its seconds, a fraction kept as one."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest

from assay.eval.types import _plain, canonical_json


def test_a_duration_is_its_seconds_and_a_fraction_of_a_second_is_kept_as_one() -> None:
    assert canonical_json(timedelta(seconds=90)) == "90"
    assert canonical_json(timedelta(milliseconds=1500)) == "1.5"
    assert canonical_json(timedelta(microseconds=1)) == "1e-06"


@pytest.mark.parametrize(
    ("held", "named"),
    [
        pytest.param([1], "list", id="a-list"),
        pytest.param({"a": [1]}, "list", id="a-list-in-a-mapping"),
        pytest.param((1, [2]), "list", id="a-list-in-a-tuple"),
        pytest.param({1, 2}, "set", id="a-set"),
        pytest.param(object(), "object", id="an-object"),
    ],
)
def test_what_has_no_form_is_refused_naming_its_type(held: Any, named: str) -> None:
    with pytest.raises(TypeError) as raised:
        canonical_json(held)

    assert str(raised.value) == f"cannot serialize {named}"


@dataclass(frozen=True)
class Nothing:
    """A default that is a thing of its own and not an empty one: nothing in it is not the
    same as no thing."""


@dataclass(frozen=True)
class Held:
    always: Any = ()
    by_default: Any = field(default=(), metadata={"where_set": True})
    made_anew: Any = field(default_factory=Nothing, metadata={"where_set": True})


def test_a_field_in_the_form_only_where_it_is_set_is_left_out_at_its_default() -> None:
    # At its default, given or made anew, it is left out; set to anything else, it is in.
    assert _plain(Held()) == {"always": []}
    assert _plain(Held(by_default="set", made_anew=(1, 2))) == {
        "always": [],
        "by_default": "set",
        "made_anew": [1, 2],
    }
    assert _plain(Held(always=1, made_anew=(1, 2))) == {
        "always": 1,
        "made_anew": [1, 2],
    }


def test_an_ordinary_field_is_in_the_form_at_its_default() -> None:
    assert _plain(Held()) == {"always": []}
    assert _plain(Held(always="x")) == {"always": "x"}
