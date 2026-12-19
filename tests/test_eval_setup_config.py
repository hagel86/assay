"""The setup block of an eval config: one command per task source, for the agent's trial to
run offline before the agent starts. A source is named by its id, as the catalog names it, so
that repositories differ; a source the block names none for runs as it always did."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_eval_config import _minimal_doc, _write_yaml

from assay.config.errors import ConfigError
from assay.eval.config import (
    config_hash_without_budget,
    eval_config_hash,
    load_eval_config,
    parse_eval_config,
)
from assay.eval.types import arm_fingerprint, canonical_json

_INSTALL = ["npm", "ci", "--offline"]
_NOT_A_TOKEN = "sk-ant-oat01-NOT-A-REAL-TOKEN-0123456789abcdef"


def _doc(setup: Any = None) -> dict[str, Any]:
    """The smallest document, with a setup block over it where one is given."""
    doc = _minimal_doc()
    if setup is not None:
        doc["setup"] = setup
    return doc


def test_a_source_s_setup_command_is_read_where_the_setup_block_names_it() -> None:
    config = parse_eval_config(_doc({"sources": {"org/repo": {"command": _INSTALL}}}))

    command = config.setup_for("org/repo")
    assert command is not None
    assert command.command == ("npm", "ci", "--offline")
    # Where the block gives no time for the command, it has ten minutes.
    assert command.timeout == timedelta(minutes=10)


def test_a_source_with_no_command_has_none_as_does_a_config_without_the_block() -> None:
    with_block = parse_eval_config(_doc({"sources": {"org/repo": {"command": _INSTALL}}}))
    without = parse_eval_config(_doc())

    assert with_block.setup_for("other/repo") is None
    assert without.setup_for("org/repo") is None
    assert without.setup == ()


def test_a_time_written_for_a_command_is_the_one_it_is_given() -> None:
    config = parse_eval_config(
        _doc({"sources": {"org/repo": {"command": _INSTALL, "timeout": "90s"}}})
    )

    command = config.setup_for("org/repo")
    assert command is not None
    assert command.timeout == timedelta(seconds=90)


def test_each_source_has_a_command_of_its_own_in_order_of_its_id() -> None:
    config = parse_eval_config(
        _doc(
            {
                "sources": {
                    "zeta/tool": {"command": ["make", "deps"], "timeout": "3m"},
                    "alpha/app": {"command": ["cargo", "fetch"]},
                }
            }
        )
    )

    assert [(one.source_id, one.command, one.timeout) for one in config.setup] == [
        ("alpha/app", ("cargo", "fetch"), timedelta(minutes=10)),
        ("zeta/tool", ("make", "deps"), timedelta(minutes=3)),
    ]
    assert config.setup_for("zeta/tool") == config.setup[1]


def test_nothing_in_a_command_is_filled_in_it_is_run_as_it_is_written() -> None:
    # The command runs in the work tree with nothing of the trial to fill: braces are its own.
    config = parse_eval_config(
        _doc({"sources": {"org/repo": {"command": ["sh", "-c", "mkdir -p {a,b}/{workdir}"]}}})
    )

    command = config.setup_for("org/repo")
    assert command is not None
    assert command.command == ("sh", "-c", "mkdir -p {a,b}/{workdir}")


def test_a_block_read_from_a_file_is_the_one_read_from_a_document(tmp_path: Path) -> None:
    doc = _doc({"sources": {"org/repo": {"command": _INSTALL, "timeout": "2m"}}})

    config = load_eval_config(_write_yaml(tmp_path, "eval.yaml", doc))

    assert config.setup == parse_eval_config(doc).setup
    assert config.setup_for("org/repo") is not None


_REFUSED = [
    pytest.param(3, "setup: expected a mapping", id="not-a-mapping"),
    pytest.param({"commands": {}}, "setup.commands: unknown key", id="unknown-key"),
    pytest.param({"sources": []}, "setup.sources: expected a mapping", id="sources-not-a-mapping"),
    pytest.param(
        {"sources": {"org/repo": _INSTALL}},
        "setup.sources.org/repo: expected a mapping",
        id="a-source-not-a-mapping",
    ),
    pytest.param(
        {"sources": {"": {"command": _INSTALL}}},
        "setup.sources: a source is named by its id, and an empty name is none",
        id="a-source-with-no-name",
    ),
    pytest.param(
        {"sources": {"org/repo": {"run": _INSTALL}}},
        "setup.sources.org/repo.run: unknown key",
        id="unknown-key-of-a-source",
    ),
    pytest.param(
        {"sources": {"org/repo": {}}},
        "setup.sources.org/repo.command: expected a list of strings",
        id="no-command",
    ),
    pytest.param(
        {"sources": {"org/repo": {"command": "npm ci"}}},
        "setup.sources.org/repo.command: expected a list of strings",
        id="a-command-not-a-list",
    ),
    pytest.param(
        {"sources": {"org/repo": {"command": []}}},
        "setup.sources.org/repo.command: must not be empty",
        id="an-empty-command",
    ),
    pytest.param(
        {"sources": {"org/repo": {"command": ["npm", 3]}}},
        "setup.sources.org/repo.command[1]: expected a non-empty string",
        id="a-word-that-is-no-string",
    ),
    pytest.param(
        {"sources": {"org/repo": {"command": [" "]}}},
        "setup.sources.org/repo.command[0]: expected a non-empty string",
        id="a-blank-word",
    ),
    pytest.param(
        {"sources": {"org/repo": {"command": _INSTALL, "timeout": "soon"}}},
        "setup.sources.org/repo.timeout: invalid duration (expected a whole number of s, m, h,"
        " d or w, such as '15m' or '7d')",
        id="a-time-that-is-no-duration",
    ),
    pytest.param(
        {"sources": {"org/repo": {"command": _INSTALL, "timeout": 10}}},
        "setup.sources.org/repo.timeout: expected a duration string such as '30m'",
        id="a-time-not-a-string",
    ),
    pytest.param(
        {"sources": {"org/repo": {"command": [_NOT_A_TOKEN]}}},
        "setup.sources.org/repo.command[0]: value looks like a credential",
        id="a-word-that-looks-like-a-credential",
    ),
]


@pytest.mark.parametrize(("setup", "line"), _REFUSED)
def test_a_setup_block_that_cannot_be_read_is_refused_naming_what_is_wrong(
    setup: Any, line: str
) -> None:
    with pytest.raises(ConfigError) as refused:
        parse_eval_config(_doc(setup))

    assert line in refused.value.problems


def test_every_thing_wrong_with_a_block_is_said_at_once() -> None:
    with pytest.raises(ConfigError) as refused:
        parse_eval_config(
            _doc({"sources": {"one/app": {"command": []}, "two/app": {"run": _INSTALL}}})
        )

    assert refused.value.problems == (
        "setup.sources.one/app.command: must not be empty",
        "setup.sources.two/app.run: unknown key",
        "setup.sources.two/app.command: expected a list of strings",
    )


def test_the_setup_a_config_names_is_part_of_what_the_config_is() -> None:
    # Two configs that differ only in setup are two configs: a run made under one cannot be
    # resumed under the other as though nothing had changed.
    plain = parse_eval_config(_doc())
    installed = parse_eval_config(_doc({"sources": {"org/repo": {"command": _INSTALL}}}))
    longer = parse_eval_config(
        _doc({"sources": {"org/repo": {"command": _INSTALL, "timeout": "11m"}}})
    )

    assert len({eval_config_hash(one) for one in (plain, installed, longer)}) == 3


def test_a_block_left_to_its_settings_names_no_command() -> None:
    config = parse_eval_config(_doc({}))

    assert config.setup == ()
    assert config.setup_for("org/repo") is None


def test_a_source_that_is_no_mapping_is_refused_and_the_sources_after_it_are_read() -> None:
    # One source's entry that cannot be read keeps the rest from being read by nothing.
    with pytest.raises(ConfigError) as refused:
        parse_eval_config(
            _doc(
                {
                    "sources": {
                        "a/app": {"command": _INSTALL},
                        "b/app": [],
                        "c/app": {"command": []},
                    }
                }
            )
        )

    assert refused.value.problems == (
        "setup.sources.b/app: expected a mapping",
        "setup.sources.c/app.command: must not be empty",
    )


# What the smallest document hashed before the setup block existed: its config's hash, the
# same with the budget left out, and its arm's fingerprint.
_BEFORE = (
    "sha256:245fc2a1b6cdcd5ceabdf0dfefcb0cf0b160c46da33f8e43e06120d24524c21c",
    "sha256:211560dec938b1b650322b108db0851b2cba51399e3a43b1351b1ac1771bfe1e",
    "sha256:17ed8921fe2e4050c0e04faa8ade1925e48af56ca59e0bcfc76dd07ddf251ee2",
)


def test_a_config_that_names_no_setup_hashes_as_it_did_before_the_block_existed() -> None:
    # The block stands in a config's canonical form only where it names a command, so that a
    # run made without one can be resumed under the config it was made with.
    plain = parse_eval_config(_doc())

    assert (
        eval_config_hash(plain),
        config_hash_without_budget(plain),
        arm_fingerprint(plain, plain.arms[0]),
    ) == _BEFORE
    assert '"setup":' not in canonical_json(plain)


def test_the_block_stands_in_the_form_where_it_names_a_command() -> None:
    installed = parse_eval_config(_doc({"sources": {"org/repo": {"command": _INSTALL}}}))

    (said,) = [part for part in canonical_json(installed).split('"setup":') if part.startswith("[")]
    assert said.startswith('[{"command":["npm","ci","--offline"],')
