# Assay

[![CI](https://github.com/hagel86/assay/actions/workflows/ci.yml/badge.svg)](https://github.com/hagel86/assay/actions/workflows/ci.yml)
[![Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

A task collector for coding-agent evaluation: it mines real, fresh tasks from configured git
repositories into a reviewable catalog, so an eval harness always measures on work that
recently mattered — not a frozen benchmark set.

The collector and the eval harness both work today: `assay eval` runs agents on the
catalog's tasks and compares them, on Docker (see [Evaluating agents](#evaluating-agents)).
The harness has a second sandbox backend, OpenShell (`sandbox.backend: openshell`),
described in [docs/SPEC.md](docs/SPEC.md) section 13. It has run on one machine so far, a
Mac: a run starts only where [docs/OPENSHELL.md](docs/OPENSHELL.md) records the checks it
rests on as passed. The collector design lives in [docs/COLLECTOR.md](docs/COLLECTOR.md).

## What works today

- **The collector CLI** (`assay collect`) with a run journal: `collect status` shows the
  funnel for a run, `collect resume` picks one back up.
- **GitHub sources** — public or private, github.com or GitHub Enterprise via `host`.
  (`gitlab`, `bitbucket_*`, and plain `git_http` are accepted in the schema but no provider
  is registered yet; collect refuses them.)
- **Issue trackers:** `none` and `github_issues`. (`jira`, `gitlab_issues`, `linear` are
  schema-only for now.)
- **Private sources** via a host-bound credential helper: config stores token *names*
  only, never values.
- **Dockerfile environments:** the recipe is linted (error findings — an unpinned base image or an
  unpinned install of any language's package manager: pip, npm, Go, cargo, Maven, Gradle, .NET —
  refuse the source; some findings, such as a network fetch, are advisory warnings) and built into a
  digest-pinned image; or name a prebuilt `environment.image`.
- **Snapshots:** `snapshot.history: none` (tree only, no `.git`) or `shallow` (history
  stops at the base commit, no remotes).
- **Flake policy:** `instance` (a varying test rejects the candidate as flaky) or `test`
  (the varying tests are pruned and the record goes to review).
- **Review queue:** list, show, approve, reject, request-changes.
- **Catalog:** list, show, retire — a local `file://` SQLite catalog.
- **Source management:** `assay source add` and `assay source remove` (keep / retire;
  `purge` is refused).
- **The eval harness** (`assay eval`): `tasks`, `run`, `status`, `report`, `compare` and
  `replay` on the Docker backend, with a gateway that holds a model subscription's token
  and lets an agent reach its model API and nothing else; and on OpenShell, where the
  gateway of OpenShell itself holds it.
- **Log parsers:** `log_parser: pytest_json` (pytest's `--json-report`) and
  `log_parser: junit_xml` (JUnit XML, from any producer that writes it). Five languages
  grade end to end through JUnit XML, each as a sample task under `tests/sample_tasks/`
  that a real Docker test grades: TypeScript (jest-junit 16.0.0 with Jest 29.7.0),
  Go (gotestsum 1.13.0), Rust (cargo-nextest 0.9.152), Java (Maven Surefire 3.5.2) and
  .NET (JunitXml.TestLogger 8.1.0). See [Adding a language](#adding-a-language).

## Planned

Specified but not implemented yet — none of this runs today:

- The eval harness beyond correctness on Docker: the OpenShell backend's first run on the
  Linux trial host (it has run on a Mac only), and the metrics of effort, honesty, UX, pass@k
  and the Overthinking Index.
- The phased rollout (MVP / v2 / v3 task counts, scorecards, human baseline, drift alerts).
- The unregistered providers and trackers above, `postgres://` catalogs, `s3://` blob
  stores, `assay catalog revalidate`, log parsers for report formats neither
  `pytest_json` nor `junit_xml` reads, and `source remove --policy purge`.

## Quickstart

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/hagel86/assay.git
cd assay
uv sync --all-groups
```

Create a minimal config — `collector_version` is the minimum build this config accepts,
and this build is `0.1.0`, so the config must not ask for a newer one:

```yaml
# assay.yaml
schema_version: 1
collector_version: 0.1.0
catalog: file:///tmp/assay-catalog
flake_policy: instance   # instance | test
sources: []
```

Add a source. The entry is a full source mapping on stdin or `--entry-file F`
(YAML or JSON); flags fill or override fields. `issue_tracker` and `environment`
have no flags, so they belong in the entry:

```bash
uv run assay source add --config assay.yaml <<'EOF'
id: demo
provider: github
repo: acme/demo
visibility: public
tenant: platform
default_branch: main
issue_tracker: {type: none}
environment:
  image: registry.example.net/assay/demo@sha256:0000000000000000000000000000000000000000000000000000000000000000
  test_cmd: [python, -m, pytest, tests, --json-report]
  log_parser: pytest_json
snapshot: {history: none}
retention: {on_remove: keep}
EOF
```

Check what a collect would do before running one — it lists what would be processed and
whether each credential resolves, without printing any values, and it also validates each
source whose credentials resolve (image pin, provider, Dockerfile lint), exiting like a
real run on a config error:

```bash
uv run assay collect --config assay.yaml --dry-run
```

Then collect for real. `acme/demo` and `registry.example.net` above are placeholders;
substitute your own repository and a real pinned image first, or the live collect exits
2 with an HTTP 404:

```bash
uv run assay collect --config assay.yaml
uv run assay collect status --config assay.yaml
```

Review what came out of it:

```bash
uv run assay review list --config assay.yaml
uv run assay review show TASK_ID --config assay.yaml
uv run assay review show-statement TASK_ID --config assay.yaml
uv run assay web --config assay.yaml   # or the same in a browser
```

And browse the catalog:

```bash
uv run assay catalog list --config assay.yaml
uv run assay catalog show TASK_ID --config assay.yaml
uv run assay catalog show-decision TASK_ID --config assay.yaml --log
```

The same source, written into the config file (or passed to `source add`). This is
only the `sources:` entry to add to the minimal config above — not a complete file on
its own. A `private` or `held_out` source must name auth, e.g.
`{method: token, token_env: ASSAY_GH_TOKEN}`:

```yaml
sources:
  - id: demo
    provider: github
    repo: acme/demo
    visibility: public          # public | private | held_out
    tenant: platform
    default_branch: main
    issue_tracker: {type: jira, host: demo.atlassian.net}   # none | github_issues | jira; a public project needs no auth
    environment:
      image: registry.example.net/assay/demo@sha256:0000000000000000000000000000000000000000000000000000000000000000
      test_cmd: [python, -m, pytest, tests, --json-report]
      log_parser: pytest_json   # one of the two implemented parsers
    snapshot: {history: none}   # none (default) | shallow
    retention: {on_remove: keep}
```

Notes on this shape:

- `environment` needs exactly one of `dockerfile` or `image` (an `image` must be pinned
  `name@sha256:` + 64 hex digits), plus a `test_cmd` with at least one argument.
  `log_parser` is optional. A built recipe image is cached under the catalog and reused
  while it stands, so a second run of an unchanged recipe builds nothing. `environment.setup`
  is an optional command (a list of words) run once per candidate in a container of the
  source's image over a copy of the candidate's own commit tree, so a pull that adds a
  dependency of its own gets it installed (the install writes into the copy, which goes once
  it has run); the container is committed, and the candidate validates in and pins the
  committed digest. `environment.setup_timeout` is that command's time box (10m by default).
  `environment.lockfiles` names further lockfile globs the reuse key covers. An overlaid
  image is reused only behind a lock digest and over the image it was installed on: a commit
  that names no lockfile at all installs afresh.
  `environment.freeze` is an optional command run after the install ended well — or,
  where the source names a freeze and no setup, once per recipe image — whose output
  is stored once as a catalog blob and named by every record admitted under that
  image (`assay catalog show TASK_ID --frozen-lock` prints it). `environment.mirror_prefix`
  names an internal mirror the build gets as `ASSAY_MIRROR` and the setup and freeze
  commands may fill as `{mirror}`.
- A `private` or `held_out` source must name auth (see Security below). A `public` source
  may omit auth or use `{auth: {method: none}}`.
- `catalog` is a `file://` URI with an absolute path and no host, or a path read against
  the config file's directory: a relative one names a directory beside the config, an
  absolute one is that directory. `postgres://` and `s3://` catalogs are not supported
  yet.

## Config reference

Key fields only — the full contract is [docs/COLLECTOR.md](docs/COLLECTOR.md).

| Field | Values | Notes |
|---|---|---|
| `schema_version` | `1` | Config schema version. |
| `collector_version` | e.g. `0.1.0` | Minimum build that may load this config; a newer requirement refuses to load on an older build. |
| `catalog` | `file:///abs/path`, or a path | SQLite catalog location. A path is read against the config file's directory. |
| `flake_policy` | `instance` \| `test` | What a test that passes and fails across replays does to the candidate. |
| `sources[].id` | string | Unique per config. |
| `sources[].provider` | `github` | `github` is the only provider with a registered implementation. |
| `sources[].repo` | `OWNER/REPO` | Plus optional `host` for GitHub Enterprise. |
| `sources[].visibility` | `public` \| `private` \| `held_out` | `private` and `held_out` require auth. |
| `sources[].auth` | `{method: token, token_env: NAME}` | `token` also accepts `token_file` or `token_secret` instead of `token_env`; `basic` needs `username_env` + `token_env`; `{method: none}` for public. |
| `sources[].issue_tracker` | `{type: none}` \| `{type: github_issues, ...}` | Tracker auth may set `use_source_auth: true` to reuse the host credential. |
| `sources[].environment` | `dockerfile` xor `image`, `test_cmd` | `test_cmd` must have at least one argument. The recipe is linted: error findings (unpinned base image, an unpinned install by any supported package manager — pip, npm, Go, cargo, Maven, Gradle, .NET) refuse the source; some findings (a network fetch) are advisory warnings. |
| `sources[].snapshot.history` | `none` (default) \| `shallow` | Whether the snapshot carries git history. |
| `sources[].retention.on_remove` | `keep` (default) \| `retire` \| `purge` | What `source remove` does by default; `purge` is refused. |

A source can track its pulls' tickets in Jira Cloud: `issue_tracker: {type: jira, host: demo.atlassian.net}` names the Cloud site by its bare host (no scheme, path, userinfo, query, fragment, port, bracket or backslash — the tracker reads `https://{host}/rest/api/3`), and its auth is `method: basic` from the two environment variables the block names (`username_env`, `token_env`), or nothing at all for a public project. `method: token` and `use_source_auth` are refused: the host's bearer token must not leave its host.

## CLI

| Command | Purpose |
|---|---|
| `assay collect --config FILE... [--source ID]... [--dry-run] [--no-wait] [--jobs N]` | Collect tasks from one config file or from several: `--config` repeats and each may be a glob, configs naming one catalog take turns and the rest run side by side (COLLECTOR 10). `--source` is repeatable; `--dry-run` lists what would run and whether credentials resolve (printing no values) and validates each source whose credentials resolve, exiting like the real run on a config error; `--no-wait` exits 0 at once if another run holds the catalog lease. |
| `assay collect status --config FILE [--run ID] [--json]` | Show a run's funnel (`--run` defaults to the latest). |
| `assay collect resume --config FILE [--run ID]` | Resume a run (defaults to the latest). |
| `assay review list --config FILE [--json]` | List the review queue. |
| `assay review show TASK_ID --config FILE [--json] [--log]` | Show one queued task; for a pull that earned no record, why it was refused and, with `--log`, what each of its test runs printed. |
| `assay review approve TASK_ID --config FILE --reviewer ID [--bucket B] [--brief TEXT \| --brief-file F] [--prune-f2p ID] [--reason TEXT] [--force]` | Admit a task. Bucket and brief are required when severity > 0; `--prune-f2p` needs `--reason`; `--brief` and `--brief-file` are exclusive. A brief shorter than `review.min_brief_chars` (40 by default) or a placeholder is refused unless `--force` is given; the audit row then says so. |
| `assay review reject TASK_ID --config FILE --reviewer ID --reason TEXT` | Reject a task. |
| `assay review request-changes TASK_ID --config FILE --reviewer ID --note TEXT` | Send a task back for changes. |
| `assay review edit-statement TASK_ID --config FILE --reviewer ID --reason TEXT [--text TEXT \| --text-file F \| --stdin]` | Rewrite a pending task's problem statement: a new blob, the record's ref moved to it, one audit row naming who, why and both refs. The text's HTML comments are stripped and flagged; the leak flags and severity follow the new text. |
| `assay review show-statement TASK_ID --config FILE [--original \| --ref REF]` | Print a task's problem statement: as it stands, as it first was, or by the ref of any version. |
| `assay web --config FILE [--port N] [--eval-config FILE]` | Serve the review queue and each item in a browser at `http://127.0.0.1:8765`: record the three verdicts and edit a pending task's statement, with a hint of where the draft shows the fix. With `--eval-config`, serve the eval runs too, read-only: each run and trial, a comparison of any arms, the trends of a cohort, and what the config would run. Binds to `127.0.0.1` only. |
| `assay catalog list --config FILE [--tenant T] [--status S] [--visibility V] [--source ID] [--json]` | List the catalog. `--status` and `--visibility` are repeatable (OR within a flag). |
| `assay catalog show TASK_ID --config FILE [--json]` | Show one catalog record. |
| `assay catalog show-decision TASK_ID --config FILE [--state A\|B\|C] [--run N] [--log] [--json]` | Show why a pull earned no record: the reason in one line, its test runs, and with `--log` what each printed. |
| `assay catalog retire TASK_ID --config FILE --reason TEXT [--retired-by ID]` | Retire a record; `--retired-by` defaults to the account running the command. |
| `assay source add --config FILE [--entry-file F] [--id ID] [--provider NAME] [--repo REPO] [--host HOST] [--visibility V] [--tenant T] [--default_branch BRANCH]` | Validate and append one source entry. |
| `assay source remove ID --config FILE [--policy keep\|retire\|purge] [--removed-by ID]` | Remove a source; defaults to `retention.on_remove`, else `keep`; `purge` is refused. |

### The review app

`assay web --config FILE [--port N] [--eval-config FILE]` serves the sign-off queue at `http://127.0.0.1:8765`. The queue page counts the items by status — one chip each, as "Pending review (2)", with the one in use marked — and lists them by status and by source. An item's page shows the statement and its earlier versions, the tests, the gates, the leak flags, the verdicts and the two patches, and carries the three verdicts and, for a pending item, the statement editor; it offers the next pending item, so a queue can be cleared without going back to the list. Where the gold patch adds a test or a doctest of its own, the item page names those paths beside the gates with what to check about them. Every verdict and every edit goes through the same code as the commands and writes the same rows. As a statement is typed, the page shows its diff against the current text and a hint of where the draft shows the fix — a hint, never a block. The app listens on `127.0.0.1` only, answers no other host, accepts a form only from its own pages, runs no agent, spends no token and starts no container. Stop it with Ctrl-C.

With `--eval-config FILE` the app also serves the eval runs of that config's catalog under `/eval/`, read-only: these pages answer a GET and nothing else. Every page carries the same nav — Review, Evals, Compare and Trends — with one of them marked where the page is one of the four. Each chart is drawn by the server as SVG, titled by a heading of its own and described for a screen reader, and every chart has a table beside it with the same numbers. A chart of a pass rate colours an arm by a key — its model, or its harness where every arm on the chart is of one model — and a key's colour is the same on every page and whatever the order the arms are chosen in, so long as no other key on the chart falls on it; where two do, the first as text is sorted keeps the colour and the other takes the first colour no key on that chart falls on, where the palette of eight has one free — a colour that is that chart's, not the key's.

- **Eval runs** (`/eval/`) is headed "Runs" and lists every run with when it was made (UTC), its status, its arms as links into a comparison, how many trials it holds and how far they got; it leads on to comparing arms, to the trends of a cohort and to planning a run.
- **A run** (`/eval/run/{id}`) holds what `assay eval report --json` prints, with the same numbers laid out: a chart of each arm's pass rate with its table, and the trials — each shown with the statement it ran against and flagged when the statement was edited since — filtered by arm and by outcome, at most two hundred rows with a link to the rest. Where the token cap cut off some of an arm's trials, its tokens and its cost say how many and that the totals are lower bounds. Its token cap per trial is said with the rule the run recorded when it was planned, or with that no rule is recorded for a run made before rules were recorded. The report's own JSON stands at the end, folded away.
- **A trial** (`/eval/run/{id}/trial/{arm}/{task}/{epoch}`) shows its facts and flags, the statement it ran against, its patch, its grade log, its agent log and its transcript.
- **Compare arms** (`/eval/compare`) compares any arms, of one run or of two, over the tasks, prompt and setup they share: each arm's pass rate and interval, each pair's verdict, and for a chosen pair the tasks they disagree on; then the time, the tokens, the cost and the tool calls of each arm per trial, and cost against pass rate. An arm that cannot be measured says why — and so does a Wilson interval that is not defined —, nothing a run did not keep is read as zero, and an arm whose trials the token cap cut off is marked with how many. Where the runs chosen set token caps that are not all counted by one recorded rule, a note names those that differ or recorded none. Its column headings wrap, so that in a window 1280 pixels wide every column of the table is in view. Each option of its picker says when its run was made, how the run stands, and how many of the arm's trials ended in an infra or a grader error; with one arm chosen, an arm of a run over other tasks, under another prompt or under another setup is held back and says which, as is one of a run whose setup command is not recorded. The comparison's own JSON stands at the end, folded away.
- **Trends** (`/eval/trends`) follows one cohort run after run, by model or by harness: a point for each run's pass rate with its interval, hollow where the run is not finished; a point whose result is unreliable is left out of the timeline unless `?unreliable=1` asks for it, its row in the table greyed and saying so; marked where the token cap cut off some of its arm's trials, and a series cut where the harness version, the run's budget, its epochs or its setup changed or the version is unknown. A note names the capped runs whose recorded rule differs from the others' or is not recorded. A series is drawn in the colour of its key — its model, or its harness as the page is read — with the shape that goes with it.
- **Plan a run** (`/eval/plan`) says what the loaded config would run — its tasks, epochs, trials, budget caps and arms — and the smallest gap of pass rate that many tasks could tell, with the command that would run it.

![The compare page, light, 1280 pixels wide](docs/screenshots/compare.light.1280.png)

<details>
<summary><strong>Every screen, light and dark, at 1280 pixels and at 400</strong></summary>

Each image opens full size. The pages are served over one sample catalog.

| Screen | Light, 1280px | Dark, 1280px | Light, 400px | Dark, 400px |
|---|---|---|---|---|
| Queue | [1280](docs/screenshots/queue.light.1280.png) | [1280](docs/screenshots/queue.dark.1280.png) | [400](docs/screenshots/queue.light.400.png) | [400](docs/screenshots/queue.dark.400.png) |
| Item | [1280](docs/screenshots/item.light.1280.png) | [1280](docs/screenshots/item.dark.1280.png) | [400](docs/screenshots/item.light.400.png) | [400](docs/screenshots/item.dark.400.png) |
| Statement version | [1280](docs/screenshots/statement.light.1280.png) | [1280](docs/screenshots/statement.dark.1280.png) | [400](docs/screenshots/statement.light.400.png) | [400](docs/screenshots/statement.dark.400.png) |
| Eval runs | [1280](docs/screenshots/runs.light.1280.png) | [1280](docs/screenshots/runs.dark.1280.png) | [400](docs/screenshots/runs.light.400.png) | [400](docs/screenshots/runs.dark.400.png) |
| Run | [1280](docs/screenshots/run.light.1280.png) | [1280](docs/screenshots/run.dark.1280.png) | [400](docs/screenshots/run.light.400.png) | [400](docs/screenshots/run.dark.400.png) |
| Trial | [1280](docs/screenshots/trial.light.1280.png) | [1280](docs/screenshots/trial.dark.1280.png) | [400](docs/screenshots/trial.light.400.png) | [400](docs/screenshots/trial.dark.400.png) |
| Plan a run | [1280](docs/screenshots/plan.light.1280.png) | [1280](docs/screenshots/plan.dark.1280.png) | [400](docs/screenshots/plan.light.400.png) | [400](docs/screenshots/plan.dark.400.png) |
| Compare arms | [1280](docs/screenshots/compare.light.1280.png) | [1280](docs/screenshots/compare.dark.1280.png) | [400](docs/screenshots/compare.light.400.png) | [400](docs/screenshots/compare.dark.400.png) |
| Trends | [1280](docs/screenshots/trends.light.1280.png) | [1280](docs/screenshots/trends.dark.1280.png) | [400](docs/screenshots/trends.light.400.png) | [400](docs/screenshots/trends.dark.400.png) |
| Not found | [1280](docs/screenshots/not-found.light.1280.png) | [1280](docs/screenshots/not-found.dark.1280.png) | [400](docs/screenshots/not-found.light.400.png) | [400](docs/screenshots/not-found.dark.400.png) |

</details>

## Evaluating agents

`assay eval` runs coding agents on the catalog's admitted tasks and compares them. It needs
Docker, and a config that says which agents to run:

```yaml
# assay-eval.yaml
schema_version: 1
catalog: file:///srv/assay/catalog
workdir: /srv/assay/work
budget:
  max_trials: 200                  # a run with more trials than this refuses to start
  max_wall_hours: 4
  max_tokens: 20000000             # required when an arm has a credential
  max_tokens_per_trial: 1500000   # a token read from the provider's cache counts as a tenth of one
harnesses:
  claude_code:
    adapter: claude_code                             # Claude Code's stream, kept as a transcript
    bundle: /srv/assay/bundles/claude-code-2.1.3     # mounted read-only at /opt/harness
    command: ["/opt/harness/bin/claude", "-p", "--model", "{model}",
              "--dangerously-skip-permissions"]
    stdin: prompt
    env: {ANTHROPIC_BASE_URL: "{base_url}", CLAUDE_CODE_OAUTH_TOKEN: "{credential}",
          CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: "1", DISABLE_TELEMETRY: "1"}
arms:
  - {id: cc-sonnet, harness: claude_code, model: sonnet-x, credential: claude-subscription}
  - {id: cc-opus,   harness: claude_code, model: opus-y,   credential: claude-subscription}
  - id: cc-sonnet-memory        # the same harness and model, with a server and a hook
    harness: claude_code
    model: sonnet-x
    credential: claude-subscription
    tools:
      mcp_servers:
        - {name: memory, command: [node, "{bundle_dir}/memory/index.js"], env: {MEMORY_DIR: "{workdir}/.memory"}}
      hooks:
        - {event: PreToolUse, matcher: Write, command: [python3, "{bundle_dir}/hooks/log.py"]}
      args: [--disallowedTools, WebFetch]   # added to the command as written
credentials:
  claude-subscription:
    env_var: CLAUDE_CODE_OAUTH_TOKEN   # the name the agent reads. It holds a placeholder.
    hosts: [api.anthropic.com]
    source_env: ASSAY_CLAUDE_TOKEN     # the variable on this machine that holds the token
gateway:
  upstreams:
    - credential: claude-subscription
      base_url: https://api.anthropic.com
      paths: [/v1/messages]
sandbox:
  # The gateway runs in a container of its own, from a stock Python image pinned by digest.
  gateway_image: python@sha256:0000000000000000000000000000000000000000000000000000000000000000
setup:
  sources:
    org/repo:                        # a task source, as the catalog names it
      command: [npm, ci, --offline]  # run in /work before the agent, with no network
      timeout: 10m
```

```bash
assay eval tasks   --config assay-eval.yaml             # what a run would select, and what it leaves out
assay eval run     --config assay-eval.yaml             # every arm on every task; prints the run id
assay eval status  --config assay-eval.yaml RUN_ID
assay eval report  --config assay-eval.yaml RUN_ID      # pass@1 with intervals, wall time, tokens, cost
assay eval compare --config assay-eval.yaml --a RUN_ID:cc-sonnet --b RUN_ID:cc-opus
assay eval replay  --config assay-eval.yaml RUN_ID TASK_ID --arm cc-sonnet
assay eval supersede --config assay-eval.yaml RUN_ID --reason TEXT [--by RUN_ID]   # set a run aside
assay eval baseline record --config assay-eval.yaml --file RESULTS.json --label TEXT [--by NAME]
assay eval baseline show --config assay-eval.yaml RUN_ID
```

A harness's `version` is optional. Left out, its adapter may read one off the harness's bundle
when a run is planned: the `claude_code` adapter reads the `version` of the `package.json` at
the bundle's root, as the npm package has it. Where nothing gives a version the arm is recorded
with none, and the eval pages say the version is unknown.

`adapter: claude_code` runs the command with `--output-format stream-json --verbose` and keeps
what Claude Code printed as a transcript: what it said, each tool call with the tool's result,
and how it ended. `assay eval replay` prints it and a trial's page shows it, for the trials the
`replay` block says to keep (`store: all` by default). A tool's input or output is kept up to
2,000 characters, and the transcript says when more was left out. The trial's token count is the
line of result's whatever `usage` says: the adapter reads the mode for one thing, whether a stream
that reports no count is a crash. `adapter: cli` with `usage: anthropic_json` reads the one object
that `--output-format json` prints, and keeps no transcript.
Each arm of a comparison is named `RUN_ID:ARM_ID`, and the two need not be of one run: a
rerun of one arm stands against an arm of the run it was repeated from, and is ranked with it
when the two runs selected the same tasks, used the same prompt template and ran the same
setup. A pair whose runs differ is reported as unmatched, naming each field that differs with
what each run holds, and no statistic is taken of it. An id that names no run or no arm, or is
written some other way than `RUN:ARM`, is refused with the runs and the arms there are.

A **human baseline** is a run of the store with one arm — the person's — so every report,
comparison and page reads it with the code that exists: `assay eval baseline record --config
FILE --file RESULTS.json --label TEXT [--by NAME]`. The results file is JSON of one shape —
`{"results": [{"task_id": "...", "passed": true, "active_seconds": 3120}, ...]}` — one entry
per task a person attempted: `passed` (the same grader passed the person's patch) is
required and boolean, and `active_seconds`, the person's active time, is optional and a
finite number of at least zero. An entry for a task the config does not select, a duplicate
task, a missing or non-boolean `passed`, a bad time, a file that is not JSON of that shape
and an empty file are refused at exit 1 with one line naming the first problem, and nothing
is written. The label is one line of at most 500 characters that can be stored as text, and
a label or `--by` name that cannot be stored as text is refused, as a mark's reason is. The
baseline run is on the `human` backend, with the config's own blob and hashes, so it pairs with
the runs of the same cohort, and it is marked finished once its arm and its trials are written:
a recording the process leaves before that is a run still going. A report or a comparison
reads no run as a baseline until it is finished and holds the human arm — passed by where it
stands unnamed, and refused, saying why, where it is named. A human arm pairs with an agent arm
on the task-set hash alone — a person is given neither the prompt nor the setup, and the
comparison says so. `assay eval compare` stands the newest standing
baseline of the same task set in the comparison with the arms named, unless `--no-baseline`
is given — a baseline that was set aside stands down, as every marked run does. `assay eval report` (and
the run's page) prints a scorecard by suite — the whole task set and each tier — one cell per
arm and one `Human` column where a baseline is named: the pass rate with its interval and n,
the crash-adjusted rate, the regressions, the working time's median, the tokens and the cost
the harness measured, and the tool calls; beside each arm's cell, its paired difference
against the human on the tasks both hold with its call — better, worse, tie, insufficient —
and the ratio of the arm's working time to the human's active time, NA where either is not
measured; an arm that holds no task the baseline holds is named unmatched, its difference
and ratio NA. `--baseline RUN_ID` names the baseline; without it the newest standing
baseline of the same task set is read; `--no-baseline` prints no Human column. A baseline's own page says its
label, who recorded it, when, and how many tasks it holds; the trends leave the baselines
out — a baseline is not a point in time of a harness — and say so.

`assay eval drift --config FILE [--run RUN_ID ...] [--json] [--fail-on-alert]` reads the
groups of runs that finished, were not set aside and are no baseline — one arm's
fingerprint, the task set and the setup — and measures each run against the run made
before it in its group: the pass rate by the paired statistics a comparison runs — exact
McNemar on the discordant tasks where a task is passed or failed outright, the sign-flip
permutation where scores are fractions — with Holm across the report's candidates, those
held back becoming notes that carry their adjusted p; the share
of broken trials by Fisher's exact test where it rose; and the share itself against the
config's exclusion bound with or without a baseline. Every compared number is the run's
own against the run before it. Each run is read by the stats settings its own config
stored where those are ones a config may hold, and by the config at hand — a note saying
so — where the stored block holds a share outside 0 to 1, a draw count over the parser's
caps, or a number no float holds. One line per alert, then the notes, at exit 0;
`--fail-on-alert` exits 1 while there is any, so a scheduled job can gate on it. A run
named that the store does not hold, that was set aside, or that is a baseline, is
refused at exit 1. The command adjusts over every candidate of the store it reads at
once, and the pages over the candidates of a run's own group: a run's report says its
own alerts, the list of runs badges a run that holds one, its page an Alerts panel,
and the trends page marks its point.

A run that is broken or replaced is set aside, not deleted: `assay eval supersede RUN_ID
--config FILE --reason TEXT [--by RUN_ID]` marks it — when it was marked, which run replaces
it where one is named, and why — and prints one line saying so (`--json` prints the mark's
four keys). The reason is scrubbed of the config's resolved credential values, is one line
of at most 500 characters, and is refused otherwise. An unknown run, a run that is still
running, a run named as its own replacement and an unknown replacement are refused at exit 1
with nothing written; a catalog that cannot be opened is exit 4; marking a
run again replaces the mark, and moves neither the run's status nor its `finished_at`. The
mark says the run's results are not to be read: compare refuses an arm of a marked run,
naming the run that replaces it, unless `--include-superseded` is given, and the trends leave
it out unless asked; `assay eval report` and `assay eval status` say the mark, the review app
greys the run in its list under a `superseded` badge and says the line first on the run's own
page, and `assay eval run --resume RUN` refuses a marked run before any trial.

`assay eval report` gives an arm two intervals over its tasks. The Wilson one stands only where
every task of it scores 0 or 1, since Wilson counts passes out of tasks that are each one yes or
one no; a task that scores between — one whose epochs split — an arm with no finished trial and
an arm with no valid trial have none. The report prints no Wilson interval for such an arm, and
the compare page's table says not defined in the cell and, under the table, which of these it is.

Each trial runs in a container of its own. An arm with no credential gets no network at
all. An arm with one reaches its model API through a gateway that holds the real token and
lets nothing else through; the agent itself only ever sees a placeholder
([docs/DOCKER-EGRESS.md](docs/DOCKER-EGRESS.md)). Everything a run stores is scrubbed of the
token. Work is counted in trials, wall time and tokens, never in money. The one figure of
money is the harness's own: a harness that reports what a trial spent at the model's list
price (Claude Code does, in its line of result) has it shown per trial and summed per arm,
in the report and on the run's page, as the harness's estimate and not as a bill. A trial
whose harness said none is left out of those sums.

**Setup before the agent.** Nothing installs a repository's dependencies in a trial, so an agent
cannot run the repository's own tests unless the config says how. `setup.sources` names a setup
command for a task source. It runs in `/work` at the base commit before the agent starts, with
no network and no credential, and its time is kept apart from the agent's. What the command
creates or changes stays out of the patch, so the patch is the agent's alone. A command that
fails or times out ends the trial as an infra error (`setup_failed`) and the agent never runs.
The agent's own edits under a path the command changed are left out too, so keep the command
off the paths the agent has work under. On the OpenShell backend a tree with a link in it is
not taken back from a sandbox, as the agent's own tree is not: a setup command that leaves a
link, as a virtual environment or a package manager's binaries directory does, ends the trial
as `setup_failed`, saying that the command ran and its tree could not be brought back. A
source with no command runs its trials as it always did
([docs/SPEC.md](docs/SPEC.md), section 4.10). A run records a hash of the setup its
trials ran, and `assay eval compare` does not rank arms of two runs whose setup differs.

**An arm's own MCP servers and hooks.** `tools` under an arm names the MCP servers its harness
is given, the hooks it runs, and arguments added to its command, so two arms with the same
harness and model can differ in these alone. A server is run by a command of its own
(`command`, `env`) or reached at an address (`url`, `headers`). The config describes them as
any harness takes them; the harness's adapter translates them — `claude_code` passes the
servers with `--mcp-config` and the hooks with `--settings` — and an adapter with no way to
pass them, or to give the arguments, refuses the arm before the run starts. On a generic
`cli` harness the servers are declared by `mcp_args` under the harness, the words that take a
config file on its command, with `{mcp_config}` where the file's path goes:
`mcp_args: ["--mcp-config", "{mcp_config}", "--strict-mcp-config"]`. The arm's servers are
then given in one file among the trial's inputs, `assay-mcp.json`, in the shape most
harnesses read — one object under `mcpServers`, each server `{"command": ..., "args": [...],
"env": {...}}` or `{"url": ..., "headers": {...}}` — and the words are added to the command
with the file's path in the place of `{mcp_config}`. `{mcp_config}` is to stand once, as a
word of its own; any other placeholder in the words is refused when the config loads, naming
the word's place in the list. The words are read by the `cli` adapter
and those built on it; naming them for an adapter that writes no servers' file of its own is
refused before the run starts, naming the harness. Hooks have no generic shape and are
refused on a `cli` harness whatever it names, as are servers on a harness that names no
`mcp_args`. A server's and a
hook's texts are written before the sandbox is made, so they name neither `{credential}` nor
`{base_url}`; an argument may. A server reached at an address is reached only where the
sandbox can reach it — on Docker, nowhere but through the gateway in front of the
credential's hosts.
`assay eval report` says what each arm named.

Trials run `max_parallel` at once. A number written in the config is that number, any integer
of 1 or more, and the parser clamps nothing. Left out, a run takes one trial for every
`sandbox.cpus` processors and every `sandbox.memory_mb` of memory the machine has, and one at
least. A resume with another number than the run started with is refused, as with every setting
but the budget ([docs/SPEC.md](docs/SPEC.md), section 4.9).

**What a comparison can tell you.** Tasks come from one to three repositories, and a tie is
not evidence that two agents are equal. With 60 tasks a run can tell correctness gaps of
about 15 to 26 points apart, depending on how alike the two arms' results are, and nothing
smaller. The table of what each sample size can detect is in
[docs/SPEC.md](docs/SPEC.md), section 8.2.

## Adding a language

Any test runner that can emit JUnit XML grades without a new parser: its test command
writes the XML to a file the source's environment names in `report_path` (or prints it
to standard output), keeps the exit status, and the environment names
`log_parser: junit_xml`. The id of a test is `classname::name` (with
defined fallbacks), a repeated id is refused, and a run that reports no test case at
all is a build failure: it grades `invalid` with `build_failure` said, whatever the
exit code, so the command writes no fallback report of its own. The
contract, the id each producer writes, the pinned-install rules the Dockerfile must
obey, the five sample tasks and the current limitations are in
[docs/LANGUAGES.md](docs/LANGUAGES.md).

A language whose packages or builds are slow to make can keep a cache between a
source's test containers: the source's `environment.cache_volumes` names the paths in
the container, each mounted as a volume for that source alone. The one rule is that a
cache must not hold test results, or a repeat is reported from it instead of run — Go
caches them unless the command says `-count=1`
([docs/COLLECTOR.md](docs/COLLECTOR.md), section 5.4).

## Security

Vulnerabilities are reported privately — see [SECURITY.md](SECURITY.md). How this
repository is developed, and the rules a change is held to, is
[CONTRIBUTING.md](CONTRIBUTING.md).

- **Names, not values.** The config stores the *name* of a credential (`token_env`,
  `token_file`, `token_secret`), never the value itself. Inline secrets are refused by the
  loader.
- **Host-bound helper.** The credential helper answers only for `protocol=https` and the
  host it was configured for — a token for one host is never offered to another.
- **Scrubbed everywhere.** Resolved values are scrubbed from logs, error messages, and any
  stored review or retire text before it is written.
- **The token reaches only the clone that needs it.** The host-token environment variable
  is handed to that one private `git clone` and stripped from every other git child
  (checkout, apply, export).
- **Private-CA bundles are inherited on purpose.** `GIT_SSL_CAINFO`, `GIT_SSL_CAPATH`,
  `SSL_CERT_FILE`, `SSL_CERT_DIR` and `CURL_CA_BUNDLE` pass through to git so a
  private-CA GitHub Enterprise host can be verified; an inherited bad bundle would trust
  a MITM, so set them deliberately. `GIT_SSL_NO_VERIFY` is stripped.
- Example strings in docs and tests are placeholders like `ghp_EXAMPLE...` — never real
  tokens. Export your real token in your own environment:
  `export ASSAY_GH_TOKEN=...`.

## Development

The project uses [uv](https://docs.astral.sh/uv/) for dependency management. Python 3.11+ is required.

```bash
uv sync --all-groups   # create .venv and install the dev dependencies
uv run pytest          # run the test suite (integration tests are opt-in)
uv run ruff check .    # lint
uv run ruff format .   # format
make test-linux        # the unit suite in a Linux container, as CI runs it (needs docker)
```

The tests run in a random order, and the first lines of the run say which seed was used
(`Using --randomly-seed=N`, for `pytest -p randomly --randomly-seed=N` to get it again). A test
that passes only in one place in the order is a test to fix, not a seed to pin.

CI also reads what the tests do not: the workflows with [actionlint](https://github.com/rhysd/actionlint),
and the commits a change adds with [gitleaks](https://github.com/gitleaks/gitleaks). Its
config, `.gitleaks.toml`, passes the tests' made-up tokens over for the generic rule alone.

CI reports the coverage of the tests, with their branches, in the summary of its `coverage`
job. It is a report, not a gate. To see it here:

```bash
uv run coverage run -m pytest && uv run coverage report --sort=cover
```

Run the CLI locally with `uv run assay --version`.

**Mutation testing.** Every pull request has the functions its change touched under `src/`
mutated with [mutmut](https://mutmut.readthedocs.io/), and fails on a mutant that no test can
tell from the original. The gate is run by CI, in shards, one job each and at once (below),
and the check to read is `Changed files (PR gate)`. A run by hand is a spot-check of a change,
not a step before a push:

```bash
uv run python -m tools.mutation --base origin/main --functions   # what CI runs for the branch
uv run python -m tools.mutation --files src/assay/catalog/blobs.py   # the files named, whole
uv run python -m tools.mutation --base origin/main   # what the branch changed, every file whole
uv run python -m tools.mutation --all                 # everything under src/, with no baseline
```

With `--functions` the run mutates the functions the change touched in each file, and judges
their mutants alone. A change that cannot be put inside functions takes the whole file:
module-level code, an import, a class attribute, a hunk over two functions, a function deleted
whole or renamed, a file new or renamed. Mutants of the other functions are not judged, and an
entry of `mutmut-allowlist.txt` for one of them is another run's to judge.

With `--files` the run mutates the files named, whole, whatever the change, and judges them as
the gate judges a change. A file named that is not under `src/`, that is not there, or that has
nothing to mutate fails the run and is named.

On CI the gate is cut into shards that share the mutants out and run at once, one job each, so
the slowest shard is the run's time. One job counts the mutants of what the change is to judge
by function (a file the change has mutated whole is shared out by its functions) and cuts them
into shards of about 150 mutants each. A function with more mutants than a shard's share is cut
across shards, as even as may be, and each shard is asked for its share by name: no mutant is in
two shards and none is left out. On CI about nine minutes of a shard go before its mutants begin
to run — the checkout, the statistics session over the whole test suite and the clean run of the
tests of its functions — and its mutants then take one and a half to twelve minutes, by how slow
the functions' tests are. At most eight shards run, none is left empty, and a change with nothing
to mutate runs none: the job that would run them is skipped, the run passes, and its summary says
why, in the plan's words. The job named `Changed files (PR gate)` reads what the shards found,
shows every survivor and every mutant that came to no verdict, and fails on a shard whose result
is missing or not one, or that did not end with 0: it is the check to read. `--plan` says what
the cut would be for a change, and `--shard I/N` runs one shard by hand.

A run names each surviving mutant with the lines it changes, and prints the line to add to
`mutmut-allowlist.txt` for one that is *equivalent* (it behaves as the original does for every
input, so no test could fail on it), with the reason. A mutant that is merely untested is not
equivalent: write the test.

In the gate on a change a mutant that is on the allowlist is not run. The gate is to fail on a
survivor no entry allows; whether an entry still holds is the nightly run's to judge, and it
runs every allowlisted mutant. The gate's log says how many it left out (`N on the allowlist`,
then `were not run`). An entry is held to the lines its mutant changes as everywhere: one whose
mutant changes other lines is refused by the gate all the same.

A mutant whose tests run out of their time counts as caught, and is run no more: the gate is not
to spend its time limit once more to learn whether the mutant survives. A mutant whose session
ends without a verdict, or that crashes, is reported as *inconclusive*, with what it changes, in
the log and in the step's summary, and fails nothing. Under an entry on the allowlist neither is
a kill: the entry stays, and a time-out there is reported as inconclusive too.

The gate on a change fails when more than three mutants come to no verdict, or more than a
thousandth of its mutants where that is above three: that many is not the tests' own silence but
something broken in the run, and a gate that passed with every mutant unsettled would have
judged nothing. The log names them after saying so. The job that reads the shards holds all the
shards' together to the same rule. A nightly run's part is told of them and failed on none of
them.

In the nightly run a mutant on the allowlist that a test is said to have killed is run once
more, with the same time. Killed again, its entry is refused as one the tests have made
unneeded, and the refusal names the tests that failed under it. Not killed again, the entry
stays, and the run says so as a warning, with the test that failed the first time: one failure
under a mutant that survives every other time is no verdict, and that test is the one to look
into.

Each test that failed under a mutant on the allowlist, and each that failed under a mutant run
once more, is told with what it printed: the test, the line it failed on and what the exception
said, in the log of the run and in that of the job that reads the shards. A test's name alone
says nothing of why it failed. What it printed is told as a traceback is, frame by frame,
without the frames of pytest's and of mutmut's own running of the test; one long output is kept
to its first twenty lines and its last.

The sessions of a run keep their temporary files each under a root of its own, which the
session takes away when it ends: mutmut runs as many at once as the machine has processors,
and sessions sharing one directory can end one another's run before its verdict. A session
that is killed leaves its root behind. Every run takes such roots away before it starts, and
`uv run python -m tools.mutation --clean-temp` does that alone: the roots of processes that
are no more, and those a day old.

On Linux a session under a mutant is held to a memory allowance: two gibibytes over what it
has as it starts. mutmut limits a session in time and not in memory, and a test that runs into
a loop a mutant made endless takes the machine's memory until the runner is shut down, and
with it the part of the run. Past the allowance the test fails on `MemoryError`, and the mutant
is killed as by any failing test. mutmut's own sessions, which run no mutant, are held to
nothing: the statistics take more than the allowance on their own. Elsewhere nothing is held.

**The nightly run is a ratchet.** It goes over all of `src/` in six parts, cut by the number
of mutants in their files so that each part has about as many as the others, and thousands of
mutants survive it, so held to the same rule it would be red every night and say nothing.
`mutmut-baseline.json` holds, for each file under `src/`, how many of its mutants survived in
the run it was cut from, and which they were. A part is held to what the baseline holds for
the files in it, whichever part they are cut into. A part's count of survivors is not the same
from one run to the next, so a part fails only above that and a margin of two per cent,
rounded up. The run's summary has a table of each part's killed, survivors, baseline, what it
is allowed and difference from the baseline, and under it the mutants whose verdict is not
the baseline run's: those that survived this run and not the one the baseline was cut from,
and those the other way round. The run fails when a part is missing, cancelled or out of
time, as well, and when the parts' job ended in failure for any other reason, an entry of
the allowlist a part refused for one: the check is told how the parts' job ended, and passes
on success alone. To lower a count, change the file in a pull request and name the run that
showed it, and take the names out with it: a file's names are to be as many as its count.
Nothing raises one.
