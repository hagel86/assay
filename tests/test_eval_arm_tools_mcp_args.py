"""A run whose arm names MCP servers on the generic `cli` harness: the harness's `mcp_args`
name the words that take the config file, the arm's servers are given by them in the trial's
invocation, and an arm naming hooks on such a harness is still refused. The arm's fingerprint
moves with its harness's words and with nothing of another harness's, and a config that names
no words loads, plans and hashes as it did before the field was here. Nothing here spends a
token, starts a container or uses the network."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, cast

from test_eval_run import _seed_env
from test_eval_run_outcomes import _graded

from assay.catalog.store import FileCatalog
from assay.eval import tools as arm_tools
from assay.eval.adapters import adapter_for
from assay.eval.config import eval_config_hash, parse_eval_config
from assay.eval.run import run_eval
from assay.eval.sandbox.base import ExecResult
from assay.eval.store import EvalStore
from assay.eval.types import ArmSpec, EvalConfig, Fingerprint, HarnessSpec
from assay.testing.fake_sandbox import FakeBackend, FakeExecStep

_MCP_ARGS = ("--mcp-config", "{mcp_config}", "--strict-mcp-config")
_SERVER = {"name": "memory", "command": ["node", "{bundle_dir}/memory/index.js"]}
_MCP_WORDS = ("--mcp-config", "/assay/in/assay-mcp.json", "--strict-mcp-config")
# What a config with no mcp_args hashed on 19 Dec 2026, before the field was here.
_AS_ON_MAIN = "sha256:a0d5da7d7b6272a36fd8e4e09785fb335a8d79951c8c18790a60b294306dea21"


def _config(mcp_args: Any) -> EvalConfig:
    harness: dict[str, Any] = {"adapter": "cli", "command": ["/bin/agent"]}
    if mcp_args is not None:
        harness["mcp_args"] = list(mcp_args)
    return parse_eval_config(
        {
            "schema_version": 1,
            "catalog": "file:///srv/assay/catalog",
            "workdir": "/srv/assay/eval-work",
            "budget": {"max_trials": 50, "max_wall_hours": 12},
            "harnesses": {"agent": harness},
            "arms": [{"id": "one", "harness": "agent", "model": "m"}],
        }
    )


def _two_harnesses(first: Any, second: Any) -> tuple[EvalConfig, ArmSpec, ArmSpec]:
    """A config over two cli harnesses and an arm on each, where only the first names
    ``first`` as its words and only the second names ``second``."""
    harness: dict[str, Any] = {"adapter": "cli", "command": ["/bin/agent"]}
    other: dict[str, Any] = {"adapter": "cli", "command": ["/bin/other"]}
    if first is not None:
        harness["mcp_args"] = list(first)
    if second is not None:
        other["mcp_args"] = list(second)
    config = parse_eval_config(
        {
            "schema_version": 1,
            "catalog": "file:///srv/assay/catalog",
            "workdir": "/srv/assay/eval-work",
            "budget": {"max_trials": 50, "max_wall_hours": 12},
            "harnesses": {"one": harness, "two": other},
            "arms": [
                {"id": "on-one", "harness": "one", "model": "m"},
                {"id": "on-two", "harness": "two", "model": "m"},
            ],
        }
    )
    return config, config.arm_by_id("on-one"), config.arm_by_id("on-two")


def _arm(tools: dict[str, Any]) -> ArmSpec:
    """An arm of the seeded catalog's harness, ``fake``, naming ``tools``."""
    (arm,) = parse_eval_config(
        {
            "schema_version": 1,
            "catalog": "file:///srv/assay/catalog",
            "workdir": "/srv/assay/eval-work",
            "budget": {"max_trials": 50, "max_wall_hours": 12},
            "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
            "arms": [{"id": "one", "harness": "fake", "model": "m", "tools": tools}],
        }
    ).arms
    return arm


def test_a_run_gives_its_harness_the_servers_by_its_words(tmp_path: Any) -> None:
    plain, trees = _seed_env(tmp_path, n_tasks=1)
    harness = HarnessSpec(
        name="fake",
        adapter="cli",
        command=("/bin/agent", "--model", "{model}"),
        mcp_args=_MCP_ARGS,
    )
    cfg = replace(plain, harnesses=(harness,), arms=(_arm({"mcp_servers": [_SERVER]}),))
    sandbox = FakeBackend(script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1))])

    out = run_eval(
        cfg,
        epochs=1,
        sandbox=sandbox,
        trees=trees,
        grader=_graded(1),
        docker_process=lambda argv, env, timeout: (0, "", ""),
    )

    assert (out.exit_code, out.status, out.completed_trials) == (0, "finished", 1)
    assert out.run_id is not None
    (spec,) = sandbox.specs
    (argv,) = [cast(Any, what)[0] for name, what in sandbox.calls if name == "exec"]
    assert argv == ("/bin/agent", "--model", "m", *_MCP_WORDS)
    assert "assay-mcp.json" in spec.input_files
    with FileCatalog(cfg.catalog_path()) as cat:
        assert EvalStore(cat).arm_tools(out.run_id) != {}


def test_what_a_cli_harness_s_words_answer_for_its_arm() -> None:
    with_words = adapter_for(_config(_MCP_ARGS).harness_by_name("agent"))
    without = adapter_for(_config(None).harness_by_name("agent"))
    servers = {"mcp_servers": [_SERVER]}
    hooks = {"hooks": [{"event": "Stop", "command": ["true"]}]}
    one = _config(None).arm_by_id("one")

    # The words are the way a cli harness declares it: with them the servers are given, and
    # hooks are refused on it whatever the arm names.
    assert (
        arm_tools.unsupported({"agent": with_words}, [replace(one, tools=_arm(servers).tools)])
        is None
    )
    said = arm_tools.unsupported({"agent": with_words}, [replace(one, tools=_arm(hooks).tools)])
    assert said is not None and "hooks" in said and "arm one" in said
    other = arm_tools.unsupported({"agent": without}, [replace(one, tools=_arm(servers).tools)])
    assert other is not None and "mcp_args" in other and "arm one" in other


def test_a_fingerprint_moves_with_its_harness_s_words_and_with_no_other_s() -> None:
    config, one, two = _two_harnesses(None, None)
    as_it_was = Fingerprint.for_arm(config, one)

    moved, one_moved, _ = _two_harnesses(_MCP_ARGS, None)
    other_moved, _, _ = _two_harnesses(None, _MCP_ARGS)

    assert Fingerprint.for_arm(moved, one_moved) != as_it_was
    assert Fingerprint.for_arm(other_moved, one) == as_it_was
    assert Fingerprint.for_arm(moved, two) == Fingerprint.for_arm(config, two)


def test_a_config_naming_no_words_hashes_as_it_did() -> None:
    config = _config(None)

    assert eval_config_hash(config) == _AS_ON_MAIN


def test_a_config_naming_words_hashes_otherly_than_one_naming_none() -> None:
    with_words = eval_config_hash(_config(_MCP_ARGS))
    without = eval_config_hash(_config(None))

    assert with_words != without
