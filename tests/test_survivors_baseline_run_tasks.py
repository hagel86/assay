"""The survivors the mutation gate named in ``src/assay/eval/run.py`` (PR #319): what
``assay eval tasks`` prints, the plan's refusals, and the trees a run builds for itself
when none is injected.

The gate named two mutants this file deliberately holds no test for, because no input
can tell them from the original:

- ``assay.eval.run.x_run_tasks__mutmut_5``: ``out`` becomes ``stream`` even when it is
  None, and ``print(file=None)`` writes to ``sys.stdout``, which is what the original
  fell back to; ``out`` is read nowhere else.
- ``assay.eval.run.x_plan__mutmut_24``: the condition always slices, and
  ``tasks[:None]`` is the whole tuple, as ``tasks`` is; with a limit given, original and
  mutant slice the same way, and nothing reads the tuple's identity.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from io import StringIO
from pathlib import Path

import pytest
import yaml
from test_eval_run import _adapter_factory, _pass_log
from test_eval_tasks import _add_record

from assay import __version__
from assay.catalog.store import FileCatalog
from assay.collect import registry
from assay.config.errors import ConfigError
from assay.eval import run as eval_run
from assay.eval.config import parse_eval_config
from assay.eval.grader import Grader
from assay.eval.run import plan, run_eval
from assay.eval.sandbox.base import ExecResult
from assay.eval.tasks import Selection, select_tasks
from assay.eval.types import EvalConfig
from assay.testing.fake_sandbox import FakeBackend, FakeExecStep
from assay.testing.fake_source import FakeSource
from assay.testing.fake_testrunner import FakeTestRunner

_GIT_ENV = {
    "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_AUTHOR_NAME": "T",
    "GIT_AUTHOR_EMAIL": "t@e",
    "GIT_COMMITTER_NAME": "T",
    "GIT_COMMITTER_EMAIL": "t@e",
}

# A test patch that applies cleanly to the tree the run builds: it adds one file.
_TEST_PATCH = (
    b"diff --git a/tests/test_added.py b/tests/test_added.py\n"
    b"new file mode 100644\n"
    b"--- /dev/null\n"
    b"+++ b/tests/test_added.py\n"
    b"@@ -0,0 +1 @@\n"
    b"+def test_added(): assert True\n"
)


def _cfg(cat_dir: Path) -> EvalConfig:
    """An eval config over the catalog at ``cat_dir``: one arm, nothing else named."""
    return parse_eval_config(
        {
            "schema_version": 1,
            "catalog": f"file://{cat_dir}",
            "workdir": str(cat_dir.parent / "work"),
            "budget": {"max_trials": 50, "max_wall_hours": 1},
            "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/true"]}},
            "arms": [{"id": "a1", "harness": "fake", "model": "m1"}],
            "tasks": {"tenant": "default", "visibility": ["public"]},
        }
    )


def _catalog_of_tasks(tmp_path: Path) -> tuple[Path, EvalConfig]:
    """A catalog of four admitted tasks over one source — two public (one with a human
    bucket, one without), one held out and one private — and a config over it."""
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir) as cat:
        _add_record(cat, 1)
        _add_record(cat, 2, human_bucket=None)
        _add_record(cat, 3, visibility="held_out")
        _add_record(cat, 4, visibility="private")
    return cat_dir, _cfg(cat_dir)


def _selection(cat_dir: Path, cfg: EvalConfig) -> Selection:
    with FileCatalog(cat_dir) as cat:
        return select_tasks(cat, cfg)


def test_the_tasks_json_holds_every_key_of_every_task_and_exclusion(tmp_path: Path) -> None:
    """``assay eval tasks --json --include-held-out`` names every selected task with its
    tier and its visibility and every excluded task with its reason, printed at indent 2
    on the stream it was given — a key renamed, a held-out task left out of the
    selection, a flat print or one that goes to the wrong stream is not the listing.

    Kills the JSON mutants the gate named: assay.eval.run.x_run_tasks__mutmut_11,
    assay.eval.run.x_run_tasks__mutmut_14, assay.eval.run.x_run_tasks__mutmut_18,
    assay.eval.run.x_run_tasks__mutmut_19, assay.eval.run.x_run_tasks__mutmut_20,
    assay.eval.run.x_run_tasks__mutmut_21, assay.eval.run.x_run_tasks__mutmut_22,
    assay.eval.run.x_run_tasks__mutmut_23, assay.eval.run.x_run_tasks__mutmut_28,
    assay.eval.run.x_run_tasks__mutmut_29, assay.eval.run.x_run_tasks__mutmut_31,
    assay.eval.run.x_run_tasks__mutmut_33, assay.eval.run.x_run_tasks__mutmut_35,
    assay.eval.run.x_run_tasks__mutmut_37 and assay.eval.run.x_run_tasks__mutmut_38.
    """
    cat_dir, cfg = _catalog_of_tasks(tmp_path)
    out = StringIO()

    assert eval_run.run_tasks(cfg, include_held_out=True, as_json=True, stream=out) == 0

    expected = {
        "selected": [
            {"task_id": "github:org/repo:1", "tier": "under_15_min", "visibility": "public"},
            {"task_id": "github:org/repo:2", "tier": None, "visibility": "public"},
            {"task_id": "github:org/repo:3", "tier": "under_15_min", "visibility": "held_out"},
        ],
        "excluded": [{"task_id": "github:org/repo:4", "reason": "private_excluded"}],
    }
    assert out.getvalue() == json.dumps(expected, indent=2) + "\n"


def test_the_tasks_text_says_the_counts_and_one_line_per_task_and_exclusion(
    tmp_path: Path,
) -> None:
    """With no flags, ``assay eval tasks`` counts the selection and the exclusions and
    says one line each, on the stream it was given: a held-out task stays out unless it
    is asked for, a task with no human bucket says ``unlabelled``, and one with a bucket
    says the bucket.

    Kills the default and text mutants the gate named:
    assay.eval.run.x_run_tasks__mutmut_1, assay.eval.run.x_run_tasks__mutmut_2,
    assay.eval.run.x_run_tasks__mutmut_3, assay.eval.run.x_run_tasks__mutmut_4,
    assay.eval.run.x_run_tasks__mutmut_6, assay.eval.run.x_run_tasks__mutmut_39,
    assay.eval.run.x_run_tasks__mutmut_40, assay.eval.run.x_run_tasks__mutmut_41,
    assay.eval.run.x_run_tasks__mutmut_42, assay.eval.run.x_run_tasks__mutmut_43,
    assay.eval.run.x_run_tasks__mutmut_44, assay.eval.run.x_run_tasks__mutmut_45,
    assay.eval.run.x_run_tasks__mutmut_46, assay.eval.run.x_run_tasks__mutmut_47,
    assay.eval.run.x_run_tasks__mutmut_48, assay.eval.run.x_run_tasks__mutmut_49,
    assay.eval.run.x_run_tasks__mutmut_50, assay.eval.run.x_run_tasks__mutmut_51,
    assay.eval.run.x_run_tasks__mutmut_52, assay.eval.run.x_run_tasks__mutmut_53,
    assay.eval.run.x_run_tasks__mutmut_54, assay.eval.run.x_run_tasks__mutmut_55,
    assay.eval.run.x_run_tasks__mutmut_56 and assay.eval.run.x_run_tasks__mutmut_57.
    """
    cat_dir, cfg = _catalog_of_tasks(tmp_path)
    out = StringIO()

    assert eval_run.run_tasks(cfg, stream=out) == 0

    assert out.getvalue() == (
        "selected: 2\n"
        "  github:org/repo:1  tier=under_15_min  visibility=public\n"
        "  github:org/repo:2  tier=unlabelled  visibility=public\n"
        "excluded: 2\n"
        "  github:org/repo:3  reason=held_out_excluded\n"
        "  github:org/repo:4  reason=private_excluded\n"
    )


def test_plan_refuses_arms_the_config_does_not_hold_and_names_them_joined(
    tmp_path: Path,
) -> None:
    """Arms the config does not hold are refused before anything is planned, every name
    in one message, joined with commas.

    Kills assay.eval.run.x_plan__mutmut_5, assay.eval.run.x_plan__mutmut_8,
    assay.eval.run.x_plan__mutmut_9 and assay.eval.run.x_plan__mutmut_10.
    """
    cat_dir, cfg = _catalog_of_tasks(tmp_path)
    sel = _selection(cat_dir, cfg)

    with pytest.raises(ConfigError) as exc_info:
        plan(cfg, sel, arms=("ghost", "wraith"))

    assert exc_info.value.problems == ("arms: unknown arm id(s): ghost, wraith",)


def test_plan_refuses_a_limit_below_one_with_the_message_that_says_why(
    tmp_path: Path,
) -> None:
    """A limit under one is refused with the message that says a limit counts tasks —
    ``tasks[:limit]`` with -1 would drop the last task and plan the rest, silently.

    Kills assay.eval.run.x_plan__mutmut_20.
    """
    cat_dir, cfg = _catalog_of_tasks(tmp_path)
    sel = _selection(cat_dir, cfg)

    with pytest.raises(ConfigError) as exc_info:
        plan(cfg, sel, limit=0)

    assert exc_info.value.problems == ("limit: expected an integer >= 1",)


def test_plan_refuses_epochs_below_one_with_the_message_that_says_why(
    tmp_path: Path,
) -> None:
    """Epochs under one are refused with the message that says so.

    Kills assay.eval.run.x_plan__mutmut_32, assay.eval.run.x_plan__mutmut_33 and
    assay.eval.run.x_plan__mutmut_34.
    """
    cat_dir, cfg = _catalog_of_tasks(tmp_path)
    sel = _selection(cat_dir, cfg)

    with pytest.raises(ConfigError) as exc_info:
        plan(cfg, sel, epochs=0)

    assert exc_info.value.problems == ("epochs: expected an integer >= 1",)


def test_a_run_with_no_trees_injected_builds_them_from_the_collector_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that is given no tree cache builds one from the config's collector config,
    at the cache directory and in the history mode the config names, and its trial runs
    on the tree it built: the app file of the cloned repository is in the cached tree,
    and the trial finishes passed.

    Kills the trees mutants the gate named: assay.eval.run.x__default_trees__mutmut_5,
    assay.eval.run.x__default_trees__mutmut_6, assay.eval.run.x__default_trees__mutmut_7,
    assay.eval.run.x__default_trees__mutmut_8, assay.eval.run.x__default_trees__mutmut_9,
    assay.eval.run.x__default_trees__mutmut_10,
    assay.eval.run.x__default_trees__mutmut_11,
    assay.eval.run.x__default_trees__mutmut_12 and
    assay.eval.run.x__default_trees__mutmut_13.
    """
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "init", "--quiet"], env=_GIT_ENV, check=True, capture_output=True
    )
    subprocess.run(["git", "-C", str(repo), "add", "."], env=_GIT_ENV, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "--quiet", "-m", "base"],
        env=_GIT_ENV,
        check=True,
        capture_output=True,
    )
    base_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        env=_GIT_ENV,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    collector = tmp_path / "collector.yaml"
    collector.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "collector_version": __version__,
                "catalog": f"file://{tmp_path / 'collect-catalog'}",
                "review": {"required": False, "mode": "auto"},
                "sources": [
                    {
                        "id": "src1",
                        "provider": "github",
                        "repo": "org/repo",
                        "visibility": "public",
                        "tenant": "platform",
                        "default_branch": "main",
                        "issue_tracker": {"type": "none"},
                        "environment": {
                            "image": "registry.example/org@sha256:" + "c" * 64,
                            "test_cmd": ["python", "-m", "pytest", "tests"],
                            "log_parser": "pytest_json",
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        registry, "_PROVIDERS", {"github": lambda _request: FakeSource(clone_url=str(repo))}
    )

    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir) as cat:
        record = _add_record(cat, 1, test_patch=_TEST_PATCH)
        cat.upsert_record(
            replace(
                record,
                source=replace(record.source, base_commit=base_sha),
                # the node ids the grade log holds, so the trial's grade passes
                fail_to_pass=("tests/test_app.py::test_f2p",),
                pass_to_pass=("tests/test_app.py::test_p2p",),
            )
        )
    cfg = parse_eval_config(
        {
            "schema_version": 1,
            "catalog": f"file://{cat_dir}",
            "workdir": str(tmp_path / "work"),
            "epochs": 1,
            "stats": {"seed": 11},
            "budget": {"max_trials": 5, "max_wall_hours": 1},
            "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
            "arms": [{"id": "arm-a", "harness": "fake", "model": "m1"}],
            "collector_config": str(collector),
            "trees": {"cache": str(tmp_path / "cache"), "history": "shallow"},
        }
    )

    out = run_eval(
        cfg,
        adapter_factory=_adapter_factory(1),
        sandbox=FakeBackend(script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1))]),
        grader=Grader(FakeTestRunner([(0, _pass_log())])),
    )

    assert out.exit_code == 0, out
    assert out.completed_trials == 1
    shallow = tmp_path / "cache" / "trees" / "shallow"
    built = list(shallow.iterdir())
    assert len(built) == 1, built
    assert (built[0] / "app.py").read_text(encoding="utf-8") == "x = 1\n"
    assert (tmp_path / "cache" / "clones").is_dir()
