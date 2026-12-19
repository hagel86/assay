"""Acceptance tests for EV1: eval types and assay-eval.yaml config loader."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from assay.config.errors import ConfigError
from assay.eval.config import eval_config_hash, load_eval_config, parse_eval_config
from assay.eval.types import Fingerprint, OpenShellSpec, SandboxConfig, arm_fingerprint
from assay.testing.fake_gateway_docker import GATEWAY_IMAGE


def _minimal_doc(**overrides: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema_version": 1,
        "catalog": "file:///srv/assay/catalog",
        "workdir": "/srv/assay/eval-work",
        "budget": {"max_trials": 50, "max_wall_hours": 12},
        "harnesses": {
            "fake_cli": {
                "adapter": "cli",
                "command": ["/opt/harness/bin/agent", "--model", "{model}", "{prompt_file}"],
                "stdin": "prompt",
                "env": {"MODE": "eval", "TOKEN": "{credential}", "API": "{base_url}"},
                "usage": "none",
            }
        },
        "arms": [{"id": "arm-a", "harness": "fake_cli", "model": "model-1"}],
    }
    doc.update(overrides)
    return doc


def _write_yaml(tmp_path: Path, name: str, data: dict[str, Any]) -> Path:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def test_valid_config_loads_and_preserves_model(tmp_path: Path) -> None:
    doc = _minimal_doc(
        sandbox={"backend": "docker", "default_timeout": "30m", "memory": "4g"},
        grading={"runs": 2, "timeout": "15m"},
        arms=[
            {
                "id": "cc-sonnet",
                "harness": "fake_cli",
                "model": "claude-sonnet-4-5",
                "timeout": "20m",
            }
        ],
    )
    cfg = load_eval_config(_write_yaml(tmp_path, "eval.yaml", doc))
    assert cfg.arms[0].model == "claude-sonnet-4-5"
    assert cfg.arms[0].allowed_models == ("claude-sonnet-4-5",)
    assert cfg.arms[0].timeout == timedelta(minutes=20)
    assert cfg.sandbox.default_timeout == timedelta(minutes=30)
    assert cfg.sandbox.memory_mb == 4096
    assert cfg.grading.timeout == timedelta(minutes=15)
    assert cfg.trees.history == "none"
    assert cfg.trees.cache == "/srv/assay/eval-work/trees"


def test_reports_multiple_errors_with_dotted_paths() -> None:
    doc = _minimal_doc(
        mystery_key=True,
        arms=[{"id": "arm-a", "harness": "missing_harness", "model": "m1"}],
    )
    with pytest.raises(ConfigError) as exc_info:
        parse_eval_config(doc)
    problems = exc_info.value.problems
    assert len(problems) >= 2
    assert any("mystery_key" in p for p in problems)
    assert any("arms[0].harness" in p for p in problems)


def test_rejects_credential_looking_literals_and_bad_reference_names() -> None:
    secret = "sk-ant-api03-AbCdEf1234567890SecretVal"
    doc = _minimal_doc(
        harnesses={
            "fake_cli": {
                "adapter": "cli",
                "command": ["/bin/agent", "{model}"],
                "env": {"API_KEY": secret},
            }
        },
        credentials={
            "c1": {
                "env_var": "CLAUDE_CODE_OAUTH_TOKEN",
                "hosts": ["api.anthropic.com"],
                "source_env": secret,
                "openshell_provider": secret,
            }
        },
        arms=[{"id": "a1", "harness": "fake_cli", "model": "m", "params": {"tok": secret}}],
    )
    with pytest.raises(ConfigError) as exc_info:
        parse_eval_config(doc)
    joined = "\n".join(exc_info.value.problems)
    assert "harnesses.fake_cli.env.API_KEY" in joined
    assert "arms[0].params.tok" in joined
    assert "credentials.c1.source_env" in joined
    assert "credentials.c1.openshell_provider" in joined
    assert secret not in joined


def test_rejects_unknown_placeholder_in_command() -> None:
    doc = _minimal_doc(
        harnesses={
            "fake_cli": {
                "adapter": "cli",
                "command": ["/bin/agent", "{model}", "{unknown_var}"],
            }
        }
    )
    with pytest.raises(ConfigError) as exc_info:
        parse_eval_config(doc)
    assert any("harnesses.fake_cli.command" in p for p in exc_info.value.problems)


def test_rejects_an_unknown_placeholder_in_the_prompt_template() -> None:
    # The template is filled for each trial with the workdir and the problem statement.
    # One that named anything else would fail every trial it rendered, and the run could
    # not be resumed with the template corrected, since the config would then differ.
    doc = _minimal_doc(prompt={"template": "Resolve {task} in {workdir}"})
    with pytest.raises(ConfigError) as exc_info:
        parse_eval_config(doc)
    assert any("prompt.template" in p and "{task}" in p for p in exc_info.value.problems)


def test_the_prompt_template_may_name_the_workdir_and_the_problem_statement() -> None:
    doc = _minimal_doc(prompt={"template": "Fix {problem_statement} (work in {workdir!r})"})
    assert parse_eval_config(doc).prompt.template.startswith("Fix {problem_statement}")


def test_rejects_an_unknown_placeholder_nested_in_a_format_spec() -> None:
    # A placeholder inside a format spec is filled from the same names, so this one
    # loads only to raise KeyError on the first prompt it renders.
    doc = _minimal_doc(prompt={"template": "cd {workdir:{w}}"})
    with pytest.raises(ConfigError) as exc_info:
        parse_eval_config(doc)
    assert any("prompt.template" in p and "{w}" in p for p in exc_info.value.problems)


def test_a_harness_s_text_may_name_a_run_parameter_in_its_format_spec() -> None:
    # A format spec is filled from the same names as the text it lays out. A harness's text
    # may name a run parameter, in the spec as in the text; the prompt template's may not.
    command = ["/opt/harness/bin/agent", "{param.effort:>{param.width}}"]
    harness = {**_minimal_doc()["harnesses"]["fake_cli"], "command": command}

    (read,) = parse_eval_config(_minimal_doc(harnesses={"fake_cli": harness})).harnesses

    assert read.command == tuple(command)
    with pytest.raises(ConfigError) as refused:
        parse_eval_config(_minimal_doc(prompt={"template": "cd {workdir:>{param.width}}"}))
    assert "prompt.template: unknown placeholder '{param.width}'" in refused.value.problems


def test_the_prompt_template_may_lay_out_what_it_names() -> None:
    # A format spec that names nothing is the template's to use.
    template = "cd {workdir:>10}, then {problem_statement!s:>5}"
    doc = _minimal_doc(prompt={"template": template})
    assert parse_eval_config(doc).prompt.template == template


def test_fingerprints_differ_by_model_and_ignore_key_order(tmp_path: Path) -> None:
    doc1 = _minimal_doc(
        arms=[
            {"id": "a1", "harness": "fake_cli", "model": "model-1", "params": {"b": "2", "a": "1"}},
            {"id": "a2", "harness": "fake_cli", "model": "model-2", "params": {"b": "2", "a": "1"}},
        ]
    )
    doc2 = {
        "arms": [
            {"params": {"a": "1", "b": "2"}, "model": "model-1", "harness": "fake_cli", "id": "a1"},
            {"params": {"a": "1", "b": "2"}, "model": "model-2", "harness": "fake_cli", "id": "a2"},
        ],
        "harnesses": doc1["harnesses"],
        "budget": {"max_wall_hours": 12, "max_trials": 50},
        "workdir": "/srv/assay/eval-work",
        "catalog": "file:///srv/assay/catalog",
        "schema_version": 1,
    }
    c1 = load_eval_config(_write_yaml(tmp_path, "c1.yaml", doc1))
    c2 = load_eval_config(_write_yaml(tmp_path, "c2.yaml", doc2))
    assert arm_fingerprint(c1, c1.arms[0]) != arm_fingerprint(c1, c1.arms[1])
    assert Fingerprint.for_arm(c1, c1.arms[0]) == Fingerprint.for_arm(c2, c2.arms[0])
    assert eval_config_hash(c1) == eval_config_hash(c2)


def test_fingerprints_differ_by_model_when_the_allowed_models_are_the_same(tmp_path: Path) -> None:
    # An arm's model is in the fingerprint in its own right, not only through the models
    # it is allowed. Those default to the model alone, so two arms that differ only in
    # model already differ in them. With the allowed models set, and the same for both,
    # the model is all that is left to tell the arms apart, and it still does.
    doc = _minimal_doc(
        arms=[
            {
                "id": "a1",
                "harness": "fake_cli",
                "model": "model-1",
                "allowed_models": ["model-1", "model-2"],
            },
            {
                "id": "a2",
                "harness": "fake_cli",
                "model": "model-2",
                "allowed_models": ["model-1", "model-2"],
            },
        ]
    )
    cfg = load_eval_config(_write_yaml(tmp_path, "c.yaml", doc))
    assert cfg.arms[0].allowed_models == cfg.arms[1].allowed_models == ("model-1", "model-2")
    assert arm_fingerprint(cfg, cfg.arms[0]) != arm_fingerprint(cfg, cfg.arms[1])


@pytest.mark.parametrize(
    ("mutator", "expected_path"),
    [
        (lambda d: d.update(epochs=0), "epochs"),
        (lambda d: d.update(max_parallel=0), "max_parallel"),
        (lambda d: d.update(grading={"runs": 0}), "grading.runs"),
        (lambda d: d["budget"].pop("max_trials"), "budget.max_trials"),
        (lambda d: d["budget"].pop("max_wall_hours"), "budget.max_wall_hours"),
        (lambda d: d.update(sandbox={"backend": "podman"}), "sandbox.backend"),
        (lambda d: d.update(trees={"history": "full"}), "trees.history"),
        (
            lambda d: d.update(sandbox={"openshell": {"max_parallel": 0}}),
            "sandbox.openshell.max_parallel",
        ),
        (lambda d: d.update(cost={"per_token": 1}), "cost"),
        (lambda d: d.update(pricing={"m": 1}), "pricing"),
        (lambda d: d["budget"].update(max_cost=10), "budget.max_cost"),
        (lambda d: d["arms"][0].update(credential="no_such_cred"), "arms[0].credential"),
        # A wall cap of infinity or NaN is not a cap: `nan` makes every deadline
        # comparison false and `inf` one that never fires.
        (lambda d: d["budget"].update(max_wall_hours=float("inf")), "budget.max_wall_hours"),
        (lambda d: d["budget"].update(max_wall_hours=float("nan")), "budget.max_wall_hours"),
        (lambda d: d["budget"].update(max_wall_hours=float("-inf")), "budget.max_wall_hours"),
    ],
)
def test_validation_rules(mutator: Any, expected_path: str) -> None:
    doc = _minimal_doc()
    mutator(doc)
    with pytest.raises(ConfigError) as exc_info:
        parse_eval_config(doc)
    assert any(expected_path in p for p in exc_info.value.problems), exc_info.value.problems


def test_a_file_that_leaves_max_parallel_out_leaves_the_number_to_the_run(tmp_path: Path) -> None:
    # How many trials run at once when the file says nothing depends on the machine the run
    # is on, so the config holds no count of its own: 0 stands for the run's to find, and
    # hashes the same as its twin, wherever each is read. A number written is that number.
    silent = load_eval_config(_write_yaml(tmp_path, "silent.yaml", _minimal_doc()))
    (tmp_path / "elsewhere").mkdir()
    twin = load_eval_config(_write_yaml(tmp_path / "elsewhere", "silent.yaml", _minimal_doc()))

    assert silent.max_parallel == 0
    assert eval_config_hash(silent) == eval_config_hash(twin)
    three = _write_yaml(tmp_path, "three.yaml", _minimal_doc(max_parallel=3))
    assert load_eval_config(three).max_parallel == 3


def test_a_document_parsed_in_code_keeps_the_defaults_of_the_types() -> None:
    # Only a file can leave something out for the run to decide. A document handed to the
    # parser in code gets the default of every setting, as it always did.
    parsed = parse_eval_config(_minimal_doc())

    assert parsed.max_parallel == 2
    on_gateway = parse_eval_config(_minimal_doc(sandbox={"backend": "openshell"}))
    assert on_gateway.sandbox.openshell.max_parallel == 2


def test_the_openshell_backend_s_own_limit_defaults_to_what_was_measured_on_a_gateway(
    tmp_path: Path,
) -> None:
    # Eight sandboxes at once were measured on one gateway and nothing beyond: that is the
    # backend's limit where a file writes none — its block left out, or there and silent —
    # and a file may lower it and raise it.
    for sandbox in ({"backend": "openshell"}, {"backend": "openshell", "openshell": {}}):
        loaded = load_eval_config(_write_yaml(tmp_path, "c.yaml", _minimal_doc(sandbox=sandbox)))

        assert loaded.sandbox.openshell.max_parallel == 8
        assert loaded.sandbox.backend == "openshell"

    for written in (1, 12):
        limit = {"max_parallel": written}
        loaded = load_eval_config(
            _write_yaml(
                tmp_path,
                "c.yaml",
                _minimal_doc(sandbox={"backend": "openshell", "openshell": limit}),
            )
        )
        assert loaded.sandbox.openshell.max_parallel == written
    # Another backend never reads the limit, and a file there keeps the one it had.
    docker = load_eval_config(_write_yaml(tmp_path, "c.yaml", _minimal_doc(sandbox={})))
    assert docker.sandbox.openshell.max_parallel == 2


def test_a_sandbox_left_to_its_settings_is_what_the_code_makes_of_one() -> None:
    # Every setting a config leaves out of its sandbox block is the default of the sandbox
    # itself, with the block there and without it, on the OpenShell backend as on Docker.
    blocks: list[dict[str, Any] | None] = [None, {}]
    for block in blocks:
        doc = _minimal_doc()
        if block is not None:
            doc["sandbox"] = block
        loaded = parse_eval_config(doc).sandbox

        assert loaded == SandboxConfig()

        on_gateway: dict[str, Any] = dict(block or {}, backend="openshell")
        loaded = parse_eval_config(_minimal_doc(sandbox=on_gateway)).sandbox
        assert loaded == SandboxConfig(backend="openshell")


def test_the_smallest_a_sandbox_setting_takes_is_one() -> None:
    # A run may be given the least of every limit that has a least.
    sandbox = {
        "pids": 1,
        "tmp_size_mb": 1,
        "max_log_mb": 1,
        "max_tree_mb": 1,
        "openshell": {"max_parallel": 1},
    }
    loaded = parse_eval_config(_minimal_doc(sandbox=sandbox)).sandbox

    assert (loaded.pids, loaded.tmp_size_mb, loaded.max_log_mb, loaded.max_tree_mb) == (1, 1, 1, 1)
    assert loaded.openshell.max_parallel == 1


def test_a_memory_size_that_is_no_size_is_refused_in_so_many_words() -> None:
    with pytest.raises(ConfigError) as exc_info:
        parse_eval_config(_minimal_doc(sandbox={"memory": "four"}))

    assert exc_info.value.problems == (
        "sandbox.memory: invalid memory size (expected '<int>m' or '<int>g')",
    )


def test_epochs_left_out_is_three_and_one_may_be_written() -> None:
    assert parse_eval_config(_minimal_doc()).epochs == 3
    assert parse_eval_config(_minimal_doc(epochs=1)).epochs == 1


def test_the_openshell_block_left_to_its_settings_is_what_the_code_makes_of_one() -> None:
    # The backend's binary, policy and workspace left out are the spec's own; written, each
    # is what was written.
    for block in ({}, {"max_parallel": 2}):
        loaded = parse_eval_config(
            _minimal_doc(sandbox={"backend": "openshell", "openshell": block})
        ).sandbox

        assert loaded.openshell == OpenShellSpec()

    written = {"binary": "/opt/openshell", "boundary_policy": "p.yaml", "workspace": "w"}
    loaded = parse_eval_config(
        _minimal_doc(sandbox={"backend": "openshell", "openshell": written})
    ).sandbox
    assert loaded.openshell == OpenShellSpec(
        binary="/opt/openshell", boundary_policy="p.yaml", workspace="w"
    )


def test_the_openshell_block_s_other_settings_of_a_file_are_what_the_code_makes_of_one(
    tmp_path: Path,
) -> None:
    written = {"binary": "/opt/openshell", "boundary_policy": "p.yaml", "workspace": "w"}
    loaded = load_eval_config(
        _write_yaml(
            tmp_path, "c.yaml", _minimal_doc(sandbox={"backend": "openshell", "openshell": written})
        )
    ).sandbox

    assert loaded.openshell == OpenShellSpec(
        binary="/opt/openshell", boundary_policy="p.yaml", workspace="w", max_parallel=8
    )


def test_gateway_backed_arm_requires_token_caps_and_nonempty_hosts() -> None:
    doc = _minimal_doc(
        credentials={
            "sub": {
                "env_var": "CLAUDE_CODE_OAUTH_TOKEN",
                "hosts": [],
                "source_env": "ASSAY_CLAUDE_TOKEN",
            }
        },
        arms=[{"id": "a1", "harness": "fake_cli", "model": "m1", "credential": "sub"}],
    )
    with pytest.raises(ConfigError) as exc_info:
        parse_eval_config(doc)
    joined = "\n".join(exc_info.value.problems)
    assert "credentials.sub.hosts" in joined
    assert "budget.max_tokens" in joined
    assert "budget.max_tokens_per_trial" in joined


def test_openshell_backend_requires_openshell_provider_on_credential() -> None:
    doc = _minimal_doc(
        sandbox={"backend": "openshell"},
        credentials={
            "sub": {
                "env_var": "CLAUDE_CODE_OAUTH_TOKEN",
                "hosts": ["api.anthropic.com"],
                "source_env": "ASSAY_CLAUDE_TOKEN",
            }
        },
        arms=[{"id": "a1", "harness": "fake_cli", "model": "m1", "credential": "sub"}],
    )
    with pytest.raises(ConfigError) as exc_info:
        parse_eval_config(doc)
    assert any("credentials.sub.openshell_provider" in p for p in exc_info.value.problems)


def test_valid_gateway_and_openshell_configs_load() -> None:
    cred = {
        "env_var": "CLAUDE_CODE_OAUTH_TOKEN",
        "hosts": ["api.anthropic.com"],
        "source_env": "ASSAY_CLAUDE_TOKEN",
        "openshell_provider": "claude-subscription",
        "shape": "anthropic",
    }
    doc = _minimal_doc(
        budget={
            "max_trials": 100,
            "max_wall_hours": 10,
            "max_tokens": 5_000_000,
            "max_tokens_per_trial": 500_000,
        },
        credentials={"claude-sub": cred},
        gateway={
            "upstreams": [
                {
                    "credential": "claude-sub",
                    "base_url": "https://api.anthropic.com",
                    "paths": ["/v1/messages"],
                }
            ]
        },
        arms=[
            {"id": "cc-1", "harness": "fake_cli", "model": "sonnet-4", "credential": "claude-sub"}
        ],
        # An arm behind a credential on the docker backend needs the gateway's image.
        sandbox={"gateway_image": GATEWAY_IMAGE},
    )
    cfg = parse_eval_config(doc)
    assert cfg.credentials[0].hosts == ("api.anthropic.com",)
    assert cfg.budget.max_tokens == 5_000_000
    assert cfg.gateway.upstreams[0].credential == "claude-sub"


def _credentialed(**overrides: Any) -> dict[str, Any]:
    """A config of one arm behind a credential, which the docker backend serves with a gateway."""
    doc = _minimal_doc(
        budget={
            "max_trials": 100,
            "max_wall_hours": 10,
            "max_tokens": 5_000_000,
            "max_tokens_per_trial": 500_000,
        },
        credentials={
            "sub": {
                "env_var": "CLAUDE_CODE_OAUTH_TOKEN",
                "hosts": ["api.anthropic.com"],
                "source_env": "ASSAY_CLAUDE_TOKEN",
            }
        },
        gateway={
            "upstreams": [
                {
                    "credential": "sub",
                    "base_url": "https://api.anthropic.com",
                    "paths": ["/v1/messages"],
                }
            ]
        },
        arms=[{"id": "a1", "harness": "fake_cli", "model": "m1", "credential": "sub"}],
    )
    doc.update(overrides)
    return doc


def test_an_arm_with_a_credential_on_docker_needs_the_gateway_image() -> None:
    # The gateway runs in a container there, and only the config can say in which image.
    with pytest.raises(ConfigError) as exc_info:
        parse_eval_config(_credentialed())
    assert any("sandbox.gateway_image" in p for p in exc_info.value.problems)
    cfg = parse_eval_config(_credentialed(sandbox={"gateway_image": GATEWAY_IMAGE}))
    assert cfg.sandbox.gateway_image == GATEWAY_IMAGE
    # No credential behind an arm, no gateway, no image asked for.
    assert parse_eval_config(_minimal_doc()).sandbox.gateway_image == ""
    # Nor on the OpenShell backend, where the credential is not a gateway's to carry.
    on_openshell = _credentialed(sandbox={"backend": "openshell"})
    on_openshell["credentials"]["sub"]["openshell_provider"] = "claude-subscription"
    assert parse_eval_config(on_openshell).sandbox.gateway_image == ""


def test_the_gateway_image_is_pinned_like_a_task_s_image() -> None:
    for image in ("python:3.12-slim", "python", "sha256:abc", "-x"):
        with pytest.raises(ConfigError) as exc_info:
            parse_eval_config(_credentialed(sandbox={"gateway_image": image}))
        problems = exc_info.value.problems
        assert any("sandbox.gateway_image" in p for p in problems), (image, problems)
        if not image.startswith("-"):
            assert any("pinned by digest" in p for p in problems), (image, problems)


def test_a_file_yaml_cannot_read_says_which_file_and_where(tmp_path: Path) -> None:
    broken = tmp_path / "eval.yaml"
    broken.write_text("sandbox: [\n", encoding="utf-8")
    unreadable = tmp_path / "other.yaml"
    unreadable.write_bytes(b"schema_version: 1\nx: \x07\n")

    with pytest.raises(ConfigError) as syntax:
        load_eval_config(broken)
    with pytest.raises(ConfigError) as special:
        load_eval_config(unreadable)

    assert re.fullmatch(r"eval\.yaml:\d+: invalid YAML \(.*\)", syntax.value.problems[0])
    assert list(special.value.problems) == [
        "other.yaml: invalid YAML (special characters are not allowed)"
    ]
