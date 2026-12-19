"""What the config reads a harness block to be: its keys, each field it holds, and what it
refuses — the block's own absence, a block that is no mapping, a key it does not know, an
adapter or a command or a version or a bundle or a stdin or a usage of no form a harness is
given them in, a credential pasted for a command's word — and how the harnesses are read one
after another, so that a block of no form refuses its own and no other."""

from __future__ import annotations

from typing import Any

import pytest

from assay.config.errors import ConfigError
from assay.eval.config import parse_eval_config

_CANARY = "sk-ant-api03-CanarySecret99887766"


def _doc(harness: Any, **arms: Any) -> dict[str, Any]:
    """A config over the one harness block ``harness``, under the name ``claude``, with an
    arm of that harness unless ``arms`` says otherwise."""
    doc: dict[str, Any] = {
        "schema_version": 1,
        "catalog": "file:///srv/assay/catalog",
        "workdir": "/srv/assay/eval-work",
        "budget": {"max_trials": 50, "max_wall_hours": 12},
        "harnesses": {"claude": harness},
        "arms": [{"id": "one", "harness": "claude", "model": "m"}],
    }
    doc.update(arms)
    return doc


def test_a_harness_is_read_field_by_field() -> None:
    config = parse_eval_config(
        _doc(
            {
                "adapter": "claude_code",
                "version": "2.1.3",
                "bundle": "/srv/assay/bundles/claude",
                "command": ["/opt/harness/bin/claude", "-p", "--model", "{model}"],
                "stdin": "prompt",
                "env": {"MODE": "{param.effort}"},
                "usage": "anthropic_json",
                "mcp_args": ["--mcp-config", "{mcp_config}"],
            }
        )
    )

    held = config.harness_by_name("claude")
    assert held.name == "claude"
    assert held.adapter == "claude_code"
    assert held.version == "2.1.3"
    assert held.bundle == "/srv/assay/bundles/claude"
    assert held.command == ("/opt/harness/bin/claude", "-p", "--model", "{model}")
    assert held.stdin == "prompt"
    assert held.env == (("MODE", "{param.effort}"),)
    assert held.usage == "anthropic_json"
    assert held.mcp_args == ("--mcp-config", "{mcp_config}")


def test_a_harness_that_names_no_field_takes_each_default() -> None:
    config = parse_eval_config(_doc({"adapter": "cli"}))

    held = config.harness_by_name("claude")
    assert held.version == ""
    assert held.bundle is None
    assert held.command == ()
    assert held.stdin == "none"
    assert held.env == ()
    assert held.usage == "none"
    assert held.mcp_args == ()


def test_a_harness_block_of_no_form_refuses_its_own_and_no_other() -> None:
    with pytest.raises(ConfigError) as refused:
        parse_eval_config(
            {
                **_doc({"adapter": "cli"}),
                "harnesses": {"abandoned": 5, "keep": {"adapter": "cli"}},
                "arms": [{"id": "one", "harness": "keep", "model": "m"}],
            }
        )

    # The one problem is the abandoned block's: keep was read all the same, and its arm found it.
    assert refused.value.problems == ("harnesses.abandoned: expected a mapping",)


def test_an_environment_value_of_no_form_to_read_is_refused() -> None:
    with pytest.raises(ConfigError) as refused:
        parse_eval_config(
            _doc({"adapter": "cli", "env": {"BAD": "{nope}", "SAID": "{param.effort}"}})
        )

    assert refused.value.problems == ("harnesses.claude.env.BAD: unknown placeholder '{nope}'",)


_AWAY = object()


@pytest.mark.parametrize(
    ("harnesses", "said"),
    [
        pytest.param(
            _AWAY,
            ("harnesses: required", "arms[0].harness: unknown harness 'claude'"),
            id="the-block-is-away",
        ),
        pytest.param(
            5,
            ("harnesses: expected a mapping", "arms[0].harness: unknown harness 'claude'"),
            id="the-block-is-no-mapping",
        ),
        pytest.param(
            {"claude": {"adapter": "cli", "nope": 1}},
            ("harnesses.claude.nope: unknown key",),
            id="a-key-nothing-reads",
        ),
        pytest.param(
            {"claude": {}},
            ("harnesses.claude.adapter: expected a non-empty string",),
            id="no-adapter",
        ),
        pytest.param(
            {"claude": {"adapter": "cli", "command": "agent"}},
            ("harnesses.claude.command: expected a list of strings",),
            id="a-command-of-no-list",
        ),
        pytest.param(
            {"claude": {"adapter": "cli", "command": [_CANARY]}},
            ("harnesses.claude.command[0]: value looks like a credential",),
            id="a-credential-for-a-word",
        ),
        pytest.param(
            {"claude": {"adapter": "cli", "version": 5}},
            ("harnesses.claude.version: expected a string",),
            id="a-version-of-no-text",
        ),
        pytest.param(
            {"claude": {"adapter": "cli", "bundle": 5}},
            ("harnesses.claude.bundle: expected a non-empty string",),
            id="a-bundle-of-no-text",
        ),
        pytest.param(
            {"claude": {"adapter": "cli", "stdin": "nope"}},
            ("harnesses.claude.stdin: expected one of prompt, none",),
            id="a-stdin-of-no-form",
        ),
        pytest.param(
            {"claude": {"adapter": "cli", "usage": "nope"}},
            ("harnesses.claude.usage: expected one of none, anthropic_json, openai_json",),
            id="a-usage-of-no-form",
        ),
        pytest.param(
            {"claude": {"adapter": "cli", "version": ""}},
            (),
            id="a-version-left-empty",
        ),
    ],
)
def test_what_a_harness_block_refuses(harnesses: Any, said: tuple[str, ...]) -> None:
    doc = _doc({"adapter": "cli"})
    if harnesses is _AWAY:
        del doc["harnesses"]
    else:
        doc["harnesses"] = harnesses

    if said == ():
        assert parse_eval_config(doc).harness_by_name("claude").version == ""
        return

    with pytest.raises(ConfigError) as refused:
        parse_eval_config(doc)

    assert refused.value.problems == said
