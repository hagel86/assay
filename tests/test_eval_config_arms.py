"""The arms of an eval config as `parse_eval_config` reads them, and what it says when one
cannot be read. A refusal names the key it is about: that line is all a user has to go on. An
arm's id, harness, model, credential, allowed models and declared confound are each refused in
the words of their own key, and the arms are refused as a whole where they are no list or none."""

from __future__ import annotations

from typing import Any

import pytest
from test_eval_config import _minimal_doc

from assay.config.errors import ConfigError
from assay.eval.config import parse_eval_config

_ARMS = [{"id": "arm-a", "harness": "fake_cli", "model": "model-1"}]


def _doc(**change: Any) -> dict[str, Any]:
    doc = _minimal_doc(arms=[dict(_ARMS[0])])
    (arm,) = doc["arms"]
    if "arms" in change:
        doc["arms"] = change["arms"]
    else:
        arm.update(change)
    return doc


def _refused(doc: dict[str, Any]) -> tuple[str, ...]:
    with pytest.raises(ConfigError) as refused:
        parse_eval_config(doc)
    return refused.value.problems


@pytest.mark.parametrize("arms", [{"id": "arm-a"}, "arm-a", 3], ids=["mapping", "text", "number"])
def test_arms_that_are_no_list_are_refused_as_a_non_empty_list(arms: Any) -> None:
    assert _refused(_doc(arms=arms))[0] == "arms: expected a non-empty list"


def test_no_arm_at_all_is_refused_as_a_non_empty_list() -> None:
    assert _refused(_doc(arms=[])) == ("arms: expected a non-empty list",)


@pytest.mark.parametrize(
    ("change", "line"),
    [
        pytest.param({"id": ""}, "arms[0].id: expected a non-empty string", id="id"),
        pytest.param({"harness": ""}, "arms[0].harness: expected a non-empty string", id="harness"),
        pytest.param(
            {"harness": "nope"}, "arms[0].harness: unknown harness 'nope'", id="unknown-harness"
        ),
        pytest.param({"model": ""}, "arms[0].model: expected a non-empty string", id="model"),
        pytest.param(
            {"credential": ""}, "arms[0].credential: expected a non-empty string", id="credential"
        ),
        pytest.param(
            {"credential": "nope"},
            "arms[0].credential: unknown credential 'nope'",
            id="unknown-credential",
        ),
        pytest.param(
            {"timeout": "soon"},
            "arms[0].timeout: invalid duration (expected a whole number of s, m, h, d or w,"
            " such as '15m' or '7d')",
            id="timeout",
        ),
        pytest.param(
            {"timeout": 5},
            "arms[0].timeout: expected a duration string such as '30m'",
            id="timeout-no-string",
        ),
        pytest.param(
            {"allowed_models": []},
            "arms[0].allowed_models: must not be empty",
            id="allowed-models-empty",
        ),
        pytest.param(
            {"allowed_models": 3},
            "arms[0].allowed_models: expected a list of strings",
            id="allowed-models-no-list",
        ),
        pytest.param(
            {"declared_confound": ""},
            "arms[0].declared_confound: expected a non-empty string",
            id="declared-confound",
        ),
    ],
)
def test_an_arm_s_setting_that_cannot_be_read_is_refused_naming_its_key(
    change: dict[str, Any], line: str
) -> None:
    # Said first: what follows may be what an arm without its credential then needs.
    assert _refused(_doc(**change))[0] == line


def test_two_arms_of_one_id_are_refused_naming_the_second() -> None:
    doc = _minimal_doc(arms=[_ARMS[0], {**_ARMS[0], "model": "model-2"}])

    assert _refused(doc) == ("arms[1].id: duplicate arm id 'arm-a'",)


def test_an_arm_whose_id_is_not_a_name_the_run_can_use_is_refused() -> None:
    assert _refused(_doc(id="Bad_ID")) == ("arms[0].id: must match [a-z0-9][a-z0-9_-]*",)


def test_an_arm_that_is_no_mapping_keeps_the_arms_after_it_from_being_read_by_nothing() -> None:
    doc = _minimal_doc(arms=[3, {**_ARMS[0], "id": "Bad_ID"}])

    assert _refused(doc) == (
        "arms[0]: expected a mapping",
        "arms[1].id: must match [a-z0-9][a-z0-9_-]*",
    )


def test_an_arm_s_settings_are_kept_as_it_gives_them() -> None:
    (arm,) = parse_eval_config(
        _doc(credential=None, allowed_models=["m1", "m2"], declared_confound="provider web search")
    ).arms

    assert (arm.id, arm.harness, arm.model) == ("arm-a", "fake_cli", "model-1")
    assert arm.allowed_models == ("m1", "m2")
    assert arm.declared_confound == "provider web search"
