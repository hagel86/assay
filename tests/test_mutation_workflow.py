"""The mutation workflow: when it runs, and what it mutates then."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

from tools import mutation

_ROOT = Path(__file__).resolve().parents[1]
_WORKFLOW = _ROOT / ".github" / "workflows" / "mutation.yml"
_NIGHTLY = "github.event_name == 'schedule' || github.event_name == 'workflow_dispatch'"


def _workflow() -> dict[str, Any]:
    """The workflow, with its ``on`` back under that name: a YAML 1.1 parser reads the bare
    word as True."""
    loaded = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return {"on" if key is True else key: value for key, value in loaded.items()}


def _ran(job: dict[str, object]) -> list[str]:
    """What a job's steps run, in order."""
    steps = job["steps"]
    assert isinstance(steps, list)
    return [step["run"] for step in steps if isinstance(step, dict) and "run" in step]


def _step(job: dict[str, object], **said: object) -> dict[str, Any]:
    """The job's one step that has each of ``said`` true of it."""
    steps = job["steps"]
    assert isinstance(steps, list)
    found = [
        step
        for step in steps
        if isinstance(step, dict) and all(step.get(k) == v for k, v in said.items())
    ]
    assert len(found) == 1, [step.get("name") or step.get("uses") for step in found]
    return found[0]


def test_a_pull_request_s_gate_is_planned_run_in_shards_and_read_together_by_one_job() -> None:
    workflow = _workflow()
    assert set(workflow or {}) == {"name", "on", "permissions", "concurrency", "jobs"}
    on = workflow["on"]
    assert set(on) == {"pull_request", "push", "schedule", "workflow_dispatch"}
    assert on["push"] == {"branches": ["main"]}
    assert workflow["permissions"] == {"contents": "read"}
    assert set(workflow["jobs"]) == {"plan", "shards", "gate", "nightly", "ratchet"}
    plan, shards, gate = (workflow["jobs"][name] for name in ("plan", "shards", "gate"))
    # The whole history: the base branch, or the commit a push started from, is diffed.
    assert plan["if"] == "github.event_name == 'pull_request' || github.event_name == 'push'"
    for job in (plan, shards):
        assert job["runs-on"] == "ubuntu-latest"
        (checkout,) = [step for step in job["steps"] if step.get("uses") == "actions/checkout@v4"]
        assert checkout["with"]["fetch-depth"] == 0
        assert _ran(job)[0] == "uv sync --all-groups --locked"
    # The plan mutates nothing. Told what to diff against, as the one job of the gate was, it
    # counts the mutants of the functions the change touched and says how many shards to cut
    # them into. A step's output is its stdout, read as lines of `name=value`: so the plan
    # says what it found on stderr, and its one line of stdout is the workflow's to read.
    ran = _ran(plan)
    (command,) = [text for text in ran if text.startswith("uv run python -m tools.mutation ")]
    assert "format('--base origin/{0}', github.event.pull_request.base.ref)" in command
    assert "format('--base {0}', github.event.before)" in command
    assert command.index("pull_request") < command.index("event.before")
    assert command.endswith(' --functions --plan >> "$GITHUB_OUTPUT"'), command
    assert len(command.splitlines()) == 1, command
    assert _step(plan, id="plan")["run"] == command
    assert plan["outputs"] == {
        "shards": "${{ steps.plan.outputs.shards }}",
        "matrix": "${{ steps.plan.outputs.matrix }}",
        "why": "${{ steps.plan.outputs.why }}",
    }
    # The gate on a change is no ratchet: it is given no baseline, and one survivor fails it.
    assert not any("--baseline" in text for job in (plan, shards, gate) for text in _ran(job))
    # As many jobs as the plan cut shards, each its own part of the mutants. One failing
    # cancels no other: each is reported on its own.
    assert shards["needs"] == "plan"
    assert shards["strategy"] == {
        "fail-fast": False,
        "matrix": "${{ fromJson(needs.plan.outputs.matrix) }}",
    }
    (command,) = [
        text for text in _ran(shards) if text.startswith("uv run python -m tools.mutation ")
    ]
    assert command.endswith(
        " --functions --shard ${{ matrix.part }}/${{ needs.plan.outputs.shards }}"
        " --result mutation-result-${{ matrix.part }}.json"
    ), command
    # Each keeps what it found, if it found anything, as a part of the nightly run does: a
    # shard that failed after it wrote its result is to be seen by the job that reads them
    # all, and one that wrote nothing keeps nothing.
    (kept,) = [step for step in shards["steps"] if step.get("uses") == "actions/upload-artifact@v7"]
    assert kept["if"] == (
        "always() && hashFiles(format('mutation-result-{0}.json', matrix.part)) != ''"
    )
    assert kept["with"] == {
        "name": "mutation-result-${{ matrix.part }}-attempt-${{ github.run_attempt }}",
        "path": "mutation-result-${{ matrix.part }}.json",
    }
    # After the plan and the shards whatever came of them, and on a change alone: a shard that
    # failed, was cancelled or never ran is one the reading is to fail on. The reading is the
    # gate's one verdict, under the name the job had when it did all of this alone.
    assert gate["name"] == "Changed files (PR gate)"
    assert gate["needs"] == ["plan", "shards"]
    assert gate["if"] == (
        "always() && (github.event_name == 'pull_request' || github.event_name == 'push')"
    )
    assert gate["runs-on"] == "ubuntu-latest"
    assert [step["uses"] for step in gate["steps"] if "uses" in step] == [
        "actions/checkout@v4",
        "astral-sh/setup-uv@v7",
        "actions/download-artifact@v8",
    ]
    (fetched,) = [
        step for step in gate["steps"] if step.get("uses") == "actions/download-artifact@v8"
    ]
    # What every attempt kept, each artifact in a directory of its own. A re-run of the failed
    # shards alone keeps what the others wrote before, and the reading goes by the newest
    # attempt of each shard.
    assert fetched["with"] == {"pattern": "mutation-result-*-attempt-*", "path": "mutation-results"}
    ran = _ran(gate)
    assert "uv sync --all-groups --locked" in ran
    # Told what came of the two jobs, which is GitHub's to say and not in any result file.
    assert ran[-1] == (
        "uv run python -m tools.mutation --join mutation-results"
        " --shards ${{ needs.plan.outputs.shards }}"
        " --ended ${{ needs.plan.result }},${{ needs.shards.result }}"
    )


def test_a_change_with_nothing_to_mutate_skips_the_shards_and_the_run_passes_with_a_summary() -> (
    None
):
    # The plan of an empty change cuts no shard. A job whose matrix holds an empty list starts
    # none, and GitHub ends it in failure, with no check to see (measured: run 48924467916): the
    # run was marked failed on a change with nothing under src/, and the gate was green. So
    # where the plan cut no shard, the job that would run them is not started. GitHub skips it
    # before its matrix is expanded, as it skips the nightly job on a pull request, and a
    # skipped job ends no run in failure. The plan's output is compared with the matrix of
    # nothing as it is by the gate: an output a job never set is equal to 0, and to nothing
    # else.
    workflow = _workflow()
    plan, shards, gate = (workflow["jobs"][name] for name in ("plan", "shards", "gate"))
    on_a_change = "github.event_name == 'pull_request' || github.event_name == 'push'"

    assert shards["if"] == f"({on_a_change}) && needs.plan.outputs.matrix != " + repr('{"part":[]}')

    # The gate runs all the same, and passes without a checkout: its one step is the run's
    # summary, which says why nothing was mutated in the plan's words, read from the plan's
    # output through the environment and not into the script. The steps after it, the checkout
    # and the reading, are given the condition of there being shards to read (held by the test
    # of a plan that failed).
    (first, *after) = gate["steps"]
    assert "run" in first and "uses" not in first, first
    assert first["env"] == {"WHY": "${{ needs.plan.outputs.why }}"}, first
    assert first["run"].splitlines() == [
        "{",
        '  echo "## Nothing to mutate"',
        '  echo "The plan cut no shard: $WHY."',
        '} >> "$GITHUB_STEP_SUMMARY"',
        'echo "mutation: nothing to mutate: the plan cut no shard: $WHY"',
    ], first
    assert [step.get("uses") for step in after] == [
        "actions/checkout@v4",
        "astral-sh/setup-uv@v7",
        None,
        "actions/download-artifact@v8",
        None,
    ], after


def test_a_plan_that_failed_or_never_ran_is_not_read_as_a_change_with_nothing_to_mutate() -> None:
    # Measured on GitHub (run 48920890173): an output a job never set compares equal to '0'
    # and to the empty string, and not to the object with an empty list that the plan prints
    # for a change with nothing to mutate. So "the plan cut no shard" is read from the plan
    # having ended well and that matrix, not from how many shards it is said to have cut. A
    # plan that failed or never ran is to go on to the reading, which fails on how the plan
    # ended; and on the schedule and by hand, where nothing is planned, the gate is not run at
    # all.
    workflow = _workflow()
    gate = workflow["jobs"]["gate"]

    assert gate["if"] == (
        "always() && (github.event_name == 'pull_request' || github.event_name == 'push')"
    )
    (first, *after) = gate["steps"]
    nothing = repr('{"part":[]}')
    assert first["if"] == (
        "needs.plan.result == 'success' && needs.plan.outputs.matrix == " + nothing
    ), first
    assert after and all(
        step["if"] == "needs.plan.result != 'success' || needs.plan.outputs.matrix != " + nothing
        for step in after
    ), after


def test_the_nightly_run_mutates_everything_in_as_many_parts_as_there_are_jobs() -> None:
    workflow = _workflow()
    assert set(workflow or {}) == {"name", "on", "permissions", "concurrency", "jobs"}
    assert isinstance(workflow["on"]["schedule"], list) and workflow["on"]["schedule"]
    assert len(str(workflow["on"]["schedule"][0]["cron"]).split()) == 5
    # One time, and off the hour: GitHub delays scheduled runs most at the start of each
    # hour, and says to pick another minute.
    assert workflow["on"]["schedule"] == [{"cron": "17 5 * * *"}]
    job = workflow["jobs"]["nightly"]
    assert job["if"] == _NIGHTLY
    assert job["runs-on"] == "ubuntu-latest"
    matrix = job["strategy"]["matrix"]
    parts = matrix["part"]
    assert parts == list(range(1, len(parts) + 1)) and len(parts) > 1
    # One part failing cancels no other: each is reported on its own.
    assert job["strategy"]["fail-fast"] is False
    ran = _ran(job)
    assert ran[-1].endswith(
        f"uv run python -m tools.mutation --all --shard ${{{{ matrix.part }}}}/{len(parts)}"
        " --baseline mutmut-baseline.json --result mutation-result-${{ matrix.part }}.json"
    )
    # Each part keeps what it found, if it found anything: a part that failed after it wrote
    # its result is to be seen by the job that reads them all, and one that wrote nothing
    # keeps nothing. With no file the upload makes no artifact (measured: run 47770944491).
    (kept,) = [step for step in job["steps"] if step.get("uses") == "actions/upload-artifact@v7"]
    assert kept["if"] == (
        "always() && hashFiles(format('mutation-result-{0}.json', matrix.part)) != ''"
    )
    # The name carries the run's attempt. Re-run, the upload of the same name conflicts with
    # nothing, but a job that looks for it is given the artifact of the attempt before, and a
    # verdict would be read off a night that is over (measured: runs 47740627513 and
    # 47741789936).
    assert kept["with"] == {
        "name": "mutation-result-${{ matrix.part }}-attempt-${{ github.run_attempt }}",
        "path": "mutation-result-${{ matrix.part }}.json",
    }


def test_the_time_boxes_are_inside_what_github_allows_and_cover_the_slowest_part() -> None:
    # GitHub ends a job at six hours whatever the workflow says, so a box written past that
    # is not the one in force. The slowest part of the run the baseline was cut from took
    # 299 minutes (run 47663527316, part 6); the nightly's box leaves it half an hour more.
    # The parts are cut by the mutants in their files since, so that they share the mutants
    # and not the time: the slowest part of the first night on that cut took 261 minutes
    # (run 48003966382, part 1), and the box stays where it was.
    workflow = _workflow()
    boxes = {name: workflow["jobs"][name]["timeout-minutes"] for name in ("shards", "nightly")}

    assert all(isinstance(box, int) and 0 < box <= 360 for box in boxes.values()), boxes
    assert boxes["nightly"] == 330
    # A shard is cut to take about fifteen minutes, and one that takes two hours is one that
    # is stuck: its box ends it, and the reading says it never reported.
    assert boxes["shards"] == 120


def test_the_parts_are_read_against_the_baseline_by_one_more_job_once_every_part_has_run() -> None:
    # A part is held to the baseline by its own run, and says nothing of a part that never
    # ended: cancelled, or over its time. So one job after them all reads what they kept,
    # and fails on a part missing. It runs whatever came of the parts, and on a pull request,
    # which has no night, not at all.
    workflow = _workflow()
    job = workflow["jobs"].get("ratchet")
    assert job is not None, "no job reads the parts against the baseline"

    assert job["needs"] == "nightly"
    assert job["if"] == f"always() && ({_NIGHTLY})"
    assert job["runs-on"] == "ubuntu-latest"
    assert [step["uses"] for step in job["steps"] if "uses" in step] == [
        "actions/checkout@v4",
        "astral-sh/setup-uv@v7",
        "actions/download-artifact@v8",
    ]
    (fetched,) = [
        step for step in job["steps"] if step.get("uses") == "actions/download-artifact@v8"
    ]
    # Only what this attempt's parts kept. Of the parts a re-run of the failed jobs does not
    # run again, the last job then has nothing, and says so: a night read in part is not a
    # verdict.
    assert fetched["with"] == {
        "pattern": "mutation-result-*-attempt-${{ github.run_attempt }}",
        "path": "mutation-results",
        "merge-multiple": True,
    }
    ran = _ran(job)
    assert ran[0] == "uv sync --all-groups --locked"
    (command,) = [text for text in ran if "tools.mutation --check" in text]
    step = _step(job, run=command)
    # bash, for `pipefail`: `tee` is last in the pipe, and the step is to fail as the check
    # did, not as tee did. Told how the parts' job ended, which is GitHub's to say and in no
    # result file: a part fails on an entry it refused, and what it wrote says nothing of it.
    assert step["shell"] == "bash"
    assert command.splitlines() == [
        'echo "## Mutants of everything, against the baseline" >> "$GITHUB_STEP_SUMMARY"',
        "uv run python -m tools.mutation --check mutation-results --baseline mutmut-baseline.json"
        ' --ended ${{ needs.nightly.result }} | tee -a "$GITHUB_STEP_SUMMARY"',
    ]


def test_the_committed_baseline_is_for_as_many_parts_as_the_nightly_run_has() -> None:
    # A baseline of another number of parts fails every part on the first night, and says so
    # once for each. The two are read together here, where both are. And what it holds, it
    # holds for files: each is one the checkout has, or the night would hold nothing to the
    # survivors of a file that was renamed.
    workflow = _workflow()
    parts = workflow["jobs"]["nightly"]["strategy"]["matrix"]["part"]
    committed = _ROOT / mutation.BASELINE

    # Nothing writes it: it is committed, and a night without it fails to read one.
    assert committed.is_file(), f"{mutation.BASELINE} is not committed"
    baseline = mutation.read_baseline(committed.read_text(encoding="utf-8"))

    assert baseline.parts == len(parts)
    assert baseline.survived
    gone = sorted(file for file in baseline.survived if not (_ROOT / file).is_file())
    assert gone == [], f"the baseline holds survivors of files the checkout does not have: {gone}"
    # The run its counts came from is named, for whoever lowers one next.
    assert baseline.run.startswith("https://github.com/hagel86/assay/actions/runs/")


def test_the_committed_baseline_names_as_many_survivors_as_it_counts() -> None:
    # A count says how many survived, and no more: one survivor gone and another new leaves it
    # where it was. The baseline names each one that survived the run it was cut from, as many
    # as it counts, so that a night can say which verdicts are not that run's.
    held = json.loads((_ROOT / mutation.BASELINE).read_text(encoding="utf-8"))
    counted = held["survived"]
    named = held.get("names") or {}

    assert sorted(named) == sorted(counted)
    assert [len(named[file]) for file in sorted(counted)] == [
        counted[file] for file in sorted(counted)
    ]


def test_the_nightly_job_s_name_is_one_github_shows_as_written_where_it_skips_the_job() -> None:
    # A pull request's run skips the nightly job before its matrix is expanded, and GitHub
    # shows a skipped job's name as written. With the part's number in the name by an
    # expression, every pull request listed `Nightly full suite (${{ matrix.part }} of 6)`
    # among its checks. When the job runs, GitHub puts the part's number after the name
    # itself (`Nightly full suite (1)`).
    job = _workflow()["jobs"]["nightly"]

    assert job["name"] == "Nightly full suite"


def test_a_run_is_cancelled_by_the_next_one_on_the_same_pull_request_or_branch() -> None:
    # A mutation run is an hour or more on some files. Its verdict on a commit that is no
    # longer the head of its pull request is worth nothing, so the next commit's run cancels
    # it instead of queueing behind it. Each pull request's runs are a group of their own, and
    # so are a branch's: a run cancels the one before it there, and none other.
    workflow = _workflow()

    assert workflow.get("concurrency") == {
        "group": "mutation-${{ github.event.pull_request.number || github.ref }}",
        "cancel-in-progress": True,
    }


def test_every_condition_is_one_that_github_evaluates_and_not_a_string_that_is_true() -> None:
    # An `if:` with characters around an expression is a string to GitHub, and a string that
    # says anything is true. `always() && hashFiles('x-${{ matrix.part }}')` is one: the part
    # in the quotes is not evaluated, and the step always runs. actionlint says so, and is not
    # in this branch's CI; so this is.
    workflow = _workflow()
    jobs = workflow["jobs"].values()
    conditions = [job["if"] for job in jobs if "if" in job]
    conditions += [step["if"] for job in jobs for step in job["steps"] if "if" in step]

    # The thirteen there are: the five jobs', the gate's six steps', and the two uploads'.
    assert len(conditions) == 13, conditions
    for condition in conditions:
        assert isinstance(condition, str) and condition.strip(), condition
        if "${{" in condition:
            assert condition.startswith("${{") and condition.endswith("}}"), condition
            assert condition.count("${{") == 1, condition
