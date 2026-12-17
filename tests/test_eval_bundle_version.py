"""The version of a harness an arm's record keeps.

A config gives a harness its ``version``. Where it gives none, the harness's adapter may read
one off its bundle when a run is planned: the generic ``cli`` adapter reads none, and the
``claude_code`` adapter reads the ``version`` of the ``package.json`` at the bundle's root, as
the npm package has it. Where neither says, the record keeps "" as it always did. An arm's
fingerprint hashes the configured version and nothing a bundle said.

No test here spends a token, starts a container or uses the network: each run is made over the
scripted sandbox.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from test_eval_run import _pass_log, _seed_env

from assay.catalog.store import FileCatalog
from assay.eval.adapters import ClaudeCodeAdapter
from assay.eval.grader import Grader
from assay.eval.run import run_eval
from assay.eval.sandbox.base import ExecResult, bundle_digest
from assay.eval.store import EvalArm, EvalStore
from assay.eval.trees import TreeCache
from assay.eval.types import EvalConfig, arm_fingerprint
from assay.testing.fake_sandbox import FakeBackend, FakeExecStep
from assay.testing.fake_testrunner import FakeTestRunner

COMMAND = ("/opt/harness/bin/claude", "-p", "--model", "{model}")
MANIFEST = '{"name": "@anthropic-ai/claude-code", "version": "2.1.3"}'  # a bundle's package.json


def _harness(
    tmp_path: Path,
    *,
    adapter: str = "claude_code",
    version: str = "",
    manifest: str | None = MANIFEST,
) -> tuple[EvalConfig, TreeCache, Path | None]:
    """A config over a catalog of one admitted task, its one harness of ``adapter`` and giving
    ``version``, with the trees a trial is cut from; and the harness's bundle, which holds
    ``manifest`` as its ``package.json`` where that is not ``None``."""
    config, trees = _seed_env(tmp_path, n_tasks=1)
    (harness,) = config.harnesses
    bundle = None
    if manifest is not None:
        bundle = tmp_path / "bundle"
        bundle.mkdir()
        (bundle / "package.json").write_text(manifest, encoding="utf-8")
    config = replace(
        config,
        harnesses=(
            replace(
                harness,
                adapter=adapter,
                version=version,
                bundle=None if bundle is None else str(bundle),
                command=COMMAND,
            ),
        ),
    )
    return config, trees, bundle


def _made(config: EvalConfig, trees: TreeCache) -> EvalArm:
    """A run of one arm over the task at both epochs, on the scripted sandbox: the arm it
    recorded."""
    out = run_eval(
        config,
        arms=["arm-a"],
        sandbox=FakeBackend(script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1))] * 2),
        trees=trees,
        grader=Grader(FakeTestRunner([(0, _pass_log())] * 2)),
    )
    assert out.run_id is not None, out.message
    with FileCatalog(config.catalog_path()) as catalog:
        (arm,) = EvalStore(catalog).arms(out.run_id)
    return arm


def test_where_the_config_gives_no_version_a_run_records_the_one_the_adapter_reads_off_the_bundle(
    tmp_path: Path,
) -> None:
    config, trees, bundle = _harness(tmp_path)
    arm = _made(config, trees)

    assert (arm.harness, arm.harness_version) == ("fake", "2.1.3")
    assert bundle is not None
    assert arm.fingerprint == arm_fingerprint(
        config, config.arms[0], bundle_digest=bundle_digest(bundle)
    )


def test_the_version_the_config_gives_stands_over_the_bundle_s(tmp_path: Path) -> None:
    arm = _made(*_harness(tmp_path, version="9.9")[:2])

    assert arm.harness_version == "9.9"


@pytest.mark.parametrize(
    ("adapter", "manifest"),
    [
        ("cli", MANIFEST),
        ("claude_code", None),
        ("claude_code", '{"name": "@anthropic-ai/claude-code"}'),
        ("claude_code", "not json"),
    ],
    ids=["cli adapter", "no bundle", "names no version", "no JSON"],
)
def test_where_nothing_gives_a_version_the_run_records_none_as_it_did(
    tmp_path: Path, adapter: str, manifest: str | None
) -> None:
    arm = _made(*_harness(tmp_path, adapter=adapter, manifest=manifest)[:2])

    assert arm.harness_version == ""


def test_an_arm_s_fingerprint_hashes_the_configured_version_and_not_what_the_bundle_said(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two runs of one config and one bundle, whose adapter reads another version of it the
    second time: the arms keep different versions and one fingerprint."""
    config, trees, _ = _harness(tmp_path)
    first = _made(config, trees)
    with monkeypatch.context() as patched:
        patched.setattr(ClaudeCodeAdapter, "bundle_version", lambda self, bundle: "9.9.9")
        second = _made(config, trees)

    assert (first.harness_version, second.harness_version) == ("2.1.3", "9.9.9")
    assert first.fingerprint == second.fingerprint


def test_an_adapter_that_cannot_read_its_bundle_s_version_takes_the_run_down_unrecorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hook that raises is a broken adapter, and is not passed over as a version unknown: the
    run does not start, and no run and no arm are recorded."""

    def broken(self: ClaudeCodeAdapter, bundle: Path) -> str | None:
        raise RuntimeError("the bundle cannot be read")

    with monkeypatch.context() as patched:
        patched.setattr(ClaudeCodeAdapter, "bundle_version", broken)
        with pytest.raises(RuntimeError, match="the bundle cannot be read"):
            _made(*_harness(tmp_path)[:2])
    with FileCatalog(tmp_path / "cat") as catalog:
        assert EvalStore(catalog).list_runs() == ()
        with catalog.transaction() as conn:
            assert conn.execute("SELECT COUNT(*) FROM eval_arms").fetchone()[0] == 0
