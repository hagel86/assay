# Contributing

Thank you for looking at assay. This page is how the repository is developed: the
setup, the commands, and the rules a change is held to.

## Setup

Python 3.11+ and [uv](https://docs.astral.sh/uv/):

```bash
git clone <this repository>
cd assay
uv sync --all-groups --locked
```

`uv lock` regenerates `uv.lock`; never hand-edit it.

## The commands

| Command | What it does |
|---|---|
| `uv run pytest` | The whole default suite. Integration tests are opt-in and left out. |
| `uv run ruff check .` | Lint. |
| `uv run ruff format --check .` | Formatting, checked (write with `uv run ruff format .`). |
| `uv run mypy` | Type check, strict, over `src/`, `tests/` and `tools/` together — over one file it reports spurious errors, so always the whole tree. |
| `make test-linux` | The unit suite in a Linux container, as CI runs it. Needs Docker, and a checkout rather than a git worktree: the tests that run git in the repository read its `.git` directory, which a worktree has as a file naming one outside it. |

The tests run in a random order, and the first lines of a run name the seed
(`Using --randomly-seed=N`; run it again with
`uv run pytest -p randomly --randomly-seed=N`). A test that passes only in one place
in the order is a test to fix, not a seed to pin.

## How a change is made here

Test first. A change starts with a failing test of the behaviour it adds:

1. **Red.** A commit with the test — and, where new names are needed, stubs that raise
   `NotImplementedError`. The test fails on its behaviour assertion, not on an import
   or a collection error.
2. **Green.** The change, so the test passes.
3. **Refactor.** Its own commit, even a small one.

Every new test is shown failing for the right reason: at the red commit, or against a
named mutant — one specific change to a file under `src/`, applied and restored. A kill
is a failing assertion; an import error is not one. No test is weakened or deleted. If
a red commit's expectation was itself wrong, the green fixes it and the green's message
says so.

Which kinds of test a change needs — unit tests alone are not among them:

- **Parses untrusted input** (logs, XML, archives, HTTP, diffs, config, Dockerfiles): a
  Hypothesis fuzz test with malformed, huge and oddly encoded input, plus a pinned
  example for each bug found.
- **Pure logic with laws** (stats, normalization, ID mapping, ordering): Hypothesis
  properties stating the law, written in the test apart from the code.
- **Changes run, resume, budget or grading flow**: a seed or an invariant in the
  whole-run simulation.
- **Touches the sandbox, the gateway, egress or a container**: a real Docker test
  (`@pytest.mark.integration`) in CI's Docker job, where a test that skips fails the
  job.

Don't add a fuzz or property test that cannot fail: name the mutant it kills.

A test that copies a repository it has just committed — to take a patch from
the copy, or to work on its tree — copies its working tree with
`copy_work_tree` (`tests/conftest.py`) and not the repository with its `.git`.
A commit returns before the maintenance git runs in the background has let the
repository go: with git 2.56 its lock stands in `.git/objects` for some
milliseconds after the commit, and a copy that takes `.git` fails now and then
on it.

## Mutation testing

Every pull request has the functions its change touched under `src/` mutated, in shards
that run at once on CI, and fails on a mutant no test can tell from the original. The gate
is CI's to run: the check to read is `Changed files (PR gate)`, the job that reads what the
shards found. A run by hand is a spot-check of a change, not a step before a push:

```bash
uv run python -m tools.mutation --base origin/main --functions   # what CI runs for the branch
uv run python -m tools.mutation --files src/assay/catalog/blobs.py   # the files named, whole
```

`--functions` mutates the functions the change touched in each file, and the whole of a
file where the change cannot be put inside functions. `--files` mutates the files named,
whole, and judges them as the gate judges a change. Without `--functions` a run against a
base mutates every changed file whole.

A survivor is allowed only when it is *equivalent* — it behaves as the original does
for every input, so no test could fail on it — and is then listed in
`mutmut-allowlist.txt` with the reason. A mutant that is merely untested is not
equivalent: write the test.

The gate on a change runs no mutant that is on the allowlist: it fails on a
survivor no entry allows, and the nightly run is the one that judges the
entries. An entry a newer test has made unneeded is refused by the nightly
run, not by the gate. The part that refuses it fails, and the run's check
fails with it: the job that reads the parts hands the check how their job
ended, and the check passes on success alone.

A run starts by taking away the temporary roots that sessions killed before it left
behind; `uv run python -m tools.mutation --clean-temp` does that alone.

A session under a mutant is held on Linux to a memory allowance, two gibibytes
over what it started with: a test that takes more fails on `MemoryError`, and
its mutant counts as killed.

A mutant whose tests ran out of time counts as caught; one whose session
ended without a verdict, or that crashed, is reported as inconclusive and
fail the gate on a change nothing, so long as no more than three do, or
than a thousandth of the run's mutants above three; a nightly run's part
is failed on none of them. In the nightly run, only a mutant on the
allowlist that
a test is said to have killed is asked for again, once and with the same
time: its entry is refused as unneeded only if it is killed again, and the
refusal names the tests that failed under it. Each test
that failed under a mutant on the allowlist, or under one asked for again, is
told with what it printed, as a traceback: read that before changing the
entry or the test.

## Pull requests

The description follows `.github/pull_request_template.md`: Summary; Motivation;
Changes; Testing, with the red and green commit shas and links to the CI runs;
Breaking changes / migration; Stack.

Work arrives in stacks. Each branch is based on its parent's branch, and its pull
request is opened against that parent's. When the base moves and the branch conflicts
with it, merge the base in (`git merge origin/<base>`). A branch that is pushed is
never force-pushed and never rebased.

## Commits

Conventional Commits, with the TDD phase in them: `test(scope): red: …`,
`feat(scope): green: …` (or `fix(scope): green: …`), `refactor(scope): …`, lower case
after the prefix. The subject is one line of at most 72 characters and the second line
is blank. No trailers of any kind — no `Co-Authored-By`, no `Signed-off-by`.

Configure your own identity before the first commit:

```bash
git config user.name "Your Name"
git config user.email "you@example.com"
```

## What CI runs

Every pull request runs the unit-and-lint matrix, the Docker job (the integration
tests, with the host rule installed first, and the Java sample's image built before
them through a cache the workflow keeps, so that its dependencies are downloaded on
a branch's first run and not on the runs after it), actionlint over the workflows, gitleaks
over the commits the change adds, the coverage report (a report, not a gate), the
mutation gate (the functions the change touched under `src/`, in shards that run at
once and are read together by `Changed files (PR gate)`; on a change with nothing under
`src/` to mutate no shard runs, the run passes and its summary says why), `OpenShell Policy`
(`.github/workflows/openshell-prover.yml`, the formal boundary proof for generated
OpenShell policies), and `Links` (`.github/workflows/links.yml`, offline local-link
checks across `README.md` and `docs/`). On the schedule, the nightly run mutates
everything under `src/` against `mutmut-baseline.json` and runs the simulation over all
340 seeds. README's Development section holds the details of the mutation ratchet.
