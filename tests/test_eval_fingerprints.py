"""What an eval config's fingerprints are made of, and the canonical form they are hashed from.

The loader's tests compare fingerprints with each other: that two arms differ, and that two
configs agree. These pin the fingerprints themselves, the form they are hashed from, and what
each one is refused by.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from assay.eval.types import (
    ArmSpec,
    BudgetSpec,
    CredentialSpec,
    EvalConfig,
    Fingerprint,
    HarnessSpec,
    PromptSpec,
    SandboxConfig,
    arm_fingerprint,
    canonical_json,
    prompt_hash,
)

BUNDLE = "sha256:" + "ab" * 32


def _reference() -> EvalConfig:
    """A config with something of its own in every place an arm's fingerprint reads: a harness
    that says more than its name, a credential, a prompt, sandbox limits, and two arms — one
    that sets all an arm can set, and one that sets only what it must."""
    return EvalConfig(
        schema_version=1,
        catalog="file:///srv/assay/catalog",
        workdir="/srv/assay/eval-work",
        budget=BudgetSpec(max_trials=50, max_wall_hours=12.0),
        harnesses=(
            HarnessSpec(
                name="cli",
                adapter="cli",
                version="1.2.3",
                command=("/opt/harness/bin/agent", "--model", "{model}"),
                stdin="prompt",
                env=(("MODE", "eval"), ("API", "{base_url}")),
            ),
        ),
        arms=(
            ArmSpec(
                id="full",
                harness="cli",
                model="m1",
                credential="anth",
                allowed_models=("m1", "m2"),
                params=(("temperature", "0"), ("top_p", "1")),
                timeout=timedelta(minutes=7),
            ),
            ArmSpec(id="bare", harness="cli", model="m2"),
        ),
        prompt=PromptSpec(template="Solve {problem_statement}.\n", include_hints=True),
        sandbox=SandboxConfig(
            backend="docker",
            cpus=1.5,
            memory_mb=2048,
            pids=100,
            tmp_size_mb=64,
            max_tree_mb=32,
            default_timeout=timedelta(minutes=20),
        ),
        credentials=(
            CredentialSpec(name="anth", env_var="ANTHROPIC_API_KEY", hosts=("api.anthropic.test",)),
        ),
    )


# Golden digests: they pin the algorithm, the "sha256:" prefix, the canonical form (keys sorted
# as text, compact separators, ASCII escapes) and every field that takes part. A fingerprint
# recorded in a catalog stops matching if any of these moves, so changing one of them is a
# deliberate act: update these values in the same commit and say why.
GOLDEN_PROMPT = "sha256:57092a56f48b43ced9e34d0b6746bd276fc4f5c450be1b316c4b32efa382bafa"
GOLDEN_FULL_ARM = "sha256:31e2b04c40c4b97c282204c3fe17d957400115481bd1ea694e5d84743e3e7d6a"
GOLDEN_BARE_ARM = "sha256:18a912f57eaedff61b243d6e73f40639e64baa4c78454c41dd68ce2b8327917c"
GOLDEN_FULL_ARM_IN_BUNDLE = (
    "sha256:ea5f91c114eb7003783b22988acfee04355682be0594993a10f32280e581ac41"
)


def test_the_hash_of_a_prompt_is_a_known_value() -> None:
    """Of the prompt's template and of whether it asks for hints, and of nothing else."""
    assert prompt_hash(_reference().prompt) == GOLDEN_PROMPT


def test_the_fingerprint_of_an_arm_is_a_known_value() -> None:
    """Of the arm's harness, its model, the models it allows, its credential's name and hosts,
    its parameters, the prompt's hash, the sandbox's limits, backend and default timeout; of
    the arm's own timeout where it sets one, in place of that default; and of no bundle."""
    config = _reference()

    assert arm_fingerprint(config, config.arms[0]) == GOLDEN_FULL_ARM
    assert arm_fingerprint(config, config.arms[1]) == GOLDEN_BARE_ARM
    assert Fingerprint.for_arm(config, config.arms[0]) == GOLDEN_FULL_ARM


def test_the_bundle_an_arm_ran_in_is_part_of_its_fingerprint() -> None:
    """With a bundle's digest given, the fingerprint is another one; ``Fingerprint.for_arm``
    hands the digest on, and gives what ``arm_fingerprint`` gives for it."""
    config = _reference()
    arm = config.arms[0]

    bundled = arm_fingerprint(config, arm, bundle_digest=BUNDLE)

    assert bundled == GOLDEN_FULL_ARM_IN_BUNDLE != GOLDEN_FULL_ARM
    assert Fingerprint.for_arm(config, arm, bundle_digest=BUNDLE) == bundled


def test_the_canonical_form_is_compact_and_sorted_by_its_keys() -> None:
    assert canonical_json({"b": 1, "a": {"d": 2, "c": 3}}) == '{"a":{"c":3,"d":2},"b":1}'


def test_the_keys_of_the_canonical_form_are_sorted_as_they_are_written() -> None:
    """A key is written as text and sorted as text: 10 before 9."""
    assert canonical_json({10: "ten", 9: "nine"}) == '{"10":"ten","9":"nine"}'


def test_the_canonical_form_writes_its_text_in_ascii() -> None:
    assert (
        canonical_json({"tenant": "pa\u00ffments \u2603"}) == '{"tenant":"pa\\u00ffments \\u2603"}'
    )


def test_a_duration_is_written_in_seconds_whole_where_it_is_whole() -> None:
    assert canonical_json(timedelta(minutes=30)) == "1800"
    assert canonical_json(timedelta(seconds=90, microseconds=500_000)) == "90.5"


def test_what_the_canonical_form_cannot_hold_is_refused_by_its_type_s_name() -> None:
    with pytest.raises(TypeError, match="^cannot serialize set$"):
        canonical_json({1, 2})


def test_an_arm_a_harness_and_a_credential_are_found_by_name_or_refused_by_it() -> None:
    config = _reference()

    assert config.arm_by_id("bare") is config.arms[1]
    assert config.harness_by_name("cli") is config.harnesses[0]
    assert config.credential_by_name("anth") is config.credentials[0]
    for by_name in (config.arm_by_id, config.harness_by_name, config.credential_by_name):
        with pytest.raises(KeyError) as refused:
            by_name("no-such-one")

        assert refused.value.args == ("no-such-one",)
