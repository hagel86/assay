"""The canonical form of a config's values, from which a config's hash and an arm's fingerprint
are taken. Each value is one JSON thing or the value is refused naming its type; a duration is
its seconds, a fraction kept as one."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from assay.eval.types import canonical_json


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


def test_a_field_in_the_form_only_where_it_is_set_is_left_out_at_nothing() -> None:
    from dataclasses import dataclass, field

    from assay.eval.types import _plain

    @dataclass(frozen=True)
    class Held:
        always: Any = ()
        where_set: Any = field(default=(), metadata={"where_set": True})

    assert _plain(Held()) == {"always": []}
    assert _plain(Held(where_set="set")) == {"always": [], "where_set": "set"}
    assert _plain(Held(always=1, where_set=(1, 2))) == {"always": 1, "where_set": [1, 2]}
