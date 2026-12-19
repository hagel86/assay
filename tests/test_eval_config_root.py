"""The root document's own settings as `parse_eval_config` reads them. A count that is no count
is refused naming its key, as every setting is; and the config says of itself that it is of the
first schema version, the only one a document may name."""

from __future__ import annotations

from typing import Any

import pytest
from test_eval_config import _minimal_doc

from assay.config.errors import ConfigError
from assay.eval.config import parse_eval_config

_NO_COUNT = [0, -1, "three", 2.5, True, None]


@pytest.mark.parametrize("given", _NO_COUNT)
def test_an_epochs_that_is_no_count_is_refused_naming_the_key(given: Any) -> None:
    with pytest.raises(ConfigError) as refused:
        parse_eval_config(_minimal_doc(epochs=given))

    assert "epochs: expected an integer >= 1" in refused.value.problems


@pytest.mark.parametrize("given", _NO_COUNT)
def test_a_max_parallel_that_is_no_count_is_refused_naming_the_key(given: Any) -> None:
    with pytest.raises(ConfigError) as refused:
        parse_eval_config(_minimal_doc(max_parallel=given))

    assert "max_parallel: expected an integer >= 1" in refused.value.problems


def test_the_config_says_it_is_of_the_first_schema_version() -> None:
    # A document naming another is refused; one naming the first is a config of the first.
    with pytest.raises(ConfigError) as refused:
        parse_eval_config(_minimal_doc(schema_version=2))

    assert refused.value.problems == ("schema_version: expected 1",)
    assert parse_eval_config(_minimal_doc()).schema_version == 1
