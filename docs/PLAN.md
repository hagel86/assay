# Assay MVP: implementation plan

This plan turns [SPEC.md](SPEC.md) and [COLLECTOR.md](COLLECTOR.md) into reviewable tasks for the MVP phase only (SPEC §11, COLLECTOR §14). Section references such as `C5.6` point at COLLECTOR.md §5.6 and `S8.4` at SPEC.md §8.4.

## 1. Conventions

- **Stack.** Python 3.11+ (CI covers 3.11 and 3.12), managed with `uv`. Package `assay` lives in `src/assay/`, tests in `tests/`. Tooling: `pytest`, `ruff`, and typing that `mypy --strict` accepts on new modules.
- **Method.** Strict TDD for every task: write the acceptance tests first, watch them fail for the right reason, write the smallest implementation that passes, then refactor. A task is done when its tests pass and the previous tasks' tests still pass.
- **Non-tautological tests.** Tests exercise behavior through public functions and the CLI: give input, assert the output or the visible side effect. They never assert on source text, on the contents of `pyproject.toml` or workflow files, or on constants by reading them back from the module under test.
- **External systems are faked.** GitHub, Jira, docker and the harness CLIs are reached only through small interfaces, and unit tests inject fakes. Git itself runs for real in tests on temporary repositories, because it is local and deterministic.
- **Integration tests are opt-in.** Anything that needs docker, the network or a real harness CLI is marked `pytest.mark.integration` and lives in `tests/integration/`. The default `pytest` run deselects them; CI never requires them.
- **Size.** Each task is one reviewable commit series of roughly under 600 lines including tests. A task that outgrows that is split before it is started, not after.

## 2. Task table

Complexity: L under a day, M one to three days, H three to five days. "Depends" lists tasks whose interfaces must be merged first.

### Foundation (first, in this order; T03 and T04 run in parallel)

| ID | Title | Cx | Depends | Spec refs |
|---|---|---|---|---|
| T01 | Repo skeleton, CLI entry point, CI | L | — | — |
| T02 | Core types with validation and JSON round-trip | M | T01 | S3.1, C8, C6 |
| T03 | Config schema and loader | M | T02 | C9, C3 (auth), C5.1 |
| T04 | File-backed catalog store | M | T02 | C2 (storage), C8, C5.9 |

### Collector

| ID | Title | Cx | Depends | Spec refs |
|---|---|---|---|---|
| T05 | Transport: retries, rate limits, secret handling | M | T03 | C3 (pagination, rate limits, auth) |
| T06 | Source-provider interface and fakes | M | T02 | C3 |
| T07 | GitHub source-provider adapter | M | T05, T06 | C3 |
| T08 | Issue-tracker interface and pull-to-ticket linking | M | T06 | C4 |
| T09 | Trackers: `none` and `github_issues` | M | T05, T08 | C4 |
| T10 | Tracker: `jira` (Cloud) | M | T05, T08 | C4, C7 |
| T11 | Candidate miner: metadata gate | M | T07, T08 | C5.1 |
| T12 | Diff split: gold patch versus test patch | M | T06 | C5.3, C7 (binary) |
| T13 | Watermarks, skip set and run journal | M | T04, T11 | C5.8, C2 (journal), C10 |
| T14 | Problem statement builder and leak stripping | M | T08, T12 | C7 |
| T15 | Environment builder: per-repo image pinned by digest | M | T03 | C5.4 |
| T16 | Test-log parsers | M | T03 | C5.5 |
| T17 | Three-configuration validation and transitions | H | T12, T15, T16 | C5.5 |
| T18 | Flake repeats and flake policies | M | T17 | C5.6 |
| T19 | Difficulty labels: size and human bucket | L | T12, T17 | C6 |
| T20 | Dedup: identity, content hash, tombstones | M | T04, T12 | C5.9 |
| T21 | Record assembly, gates G1–G3 and admission | M | T13, T14, T18, T19, T20 | C5.7, C8, C12 (admission path) |
| T22 | Sign-off queue | M | T04, T21 | C12 |
| T23 | `assay collect`, `status`, `resume` | M | T13, T21 | C10 |
| T24 | `assay catalog`, `assay source`, `assay review` | M | T03, T04, T22 | C10, C11 |

### Harness adapters

| ID | Title | Cx | Depends | Spec refs |
|---|---|---|---|---|
| T25 | `HarnessAdapter` interface, contract suite, scripted adapter | M | T02 | S3.1 |
| T26 | Claude Code adapter | M | T25 | S3.2, S9.2 |
| T27 | Codex CLI adapter | M | T26 | S3.2 |

### Runner and grader

| ID | Title | Cx | Depends | Spec refs |
|---|---|---|---|---|
| T28 | Sandbox backend: container per run, limits, protected paths | H | T25, T15 | S4.1–S4.4, S4.8 |
| T29 | Runner: trials, epochs, budgets, error classes | H | T28 | S4.5–S4.7 |
| T30 | `TaskRecord` to `TaskSpec` loader | M | T02, T04 | C8 (mapping), S2.3 |
| T31 | Grader: F2P/P2P, exit-status cross-check, protected-path diff | H | T28, T30 | S2.2, S4.8 |
| T32 | Price table and cost | L | T02 | S5 (cost), S4.2 |
| T33 | Run store: results, events, content refs | M | T02 | S9.1 |

### Metrics, statistics, scorecard

| ID | Title | Cx | Depends | Spec refs |
|---|---|---|---|---|
| T34 | Per-trial and per-task metrics | M | T29, T32, T33 | S5 |
| T35 | Overthinking Index | M | T34 | S5 (OI) |
| T36 | pass@k and pass^k | L | T34 | S5 |
| T37 | Statistics: CIs, paired differences, MDE | H | T34 | S8.1, S8.2 |
| T38 | Decision rules | M | T37 | S8.4 |
| T39 | Scorecard and `assay report` | M | T35, T36, T38 | S8.3 |
| T40 | End-to-end smoke: collect, run, scorecard | M | T23, T26, T27, T29, T39 | S11 |

## 3. Tasks

Paths under `src/assay/` are abbreviated; `tests/unit/…` mirrors the package path.

### Foundation

#### T01 — Repo skeleton, CLI entry point, CI (L)

**Goal.** A working package that installs with `uv`, prints its version and runs lint and tests in CI on Python 3.11 and 3.12.

**Files.** `pyproject.toml` (hatchling or `uv_build`, `uv.lock`, pytest, ruff and mypy configuration, `integration` marker), `.github/workflows/ci.yml`, `src/assay/__init__.py` (`__version__`), `src/assay/cli.py`, `tests/unit/test_cli.py`.

**Acceptance tests.**
- `assay --version` (invoked through the console entry point) prints one line that equals the package's importable version and exits 0.
- `assay --help` exits 0 and lists the top-level command groups; `assay` with no arguments exits non-zero and prints usage.
- An unknown subcommand exits with a usage error and names the unknown word.

**Out of scope.** Any real command. The workflow file and `pyproject.toml` are reviewed by eye; no test reads them.

#### T02 — Core types with validation and JSON round-trip (M)

**Goal.** The dataclasses and enums of SPEC §3.1 and the task record types of COLLECTOR §8, with validation at construction and a stable JSON form.

**Files.** `src/assay/types/` (`spec.py`, `run.py`, `catalog.py`, `json.py`), `tests/unit/types/`.

**Acceptance tests.**
- Every SPEC §3.1 type and every COLLECTOR §8 record type can be built with valid values and round-trips through `to_json`/`from_json` with equality, including nested tuples, mappings, `UUID`, `datetime` and `date`.
- JSON datetimes carry a timezone: a naive `datetime` is rejected with a message naming the field; a round-tripped value keeps the instant.
- Enum values that are not members (for example `Outcome("win")`) raise, and the serialized form uses the member's string value, not its Python name.
- Validation rejects: negative counts or seconds; `f2p_passed > f2p_total`; an empty `task_id`; an `image` without a digest; `AdmissionStatus.REJECTED` without a `rejection_code`; `valid_reward=False` on `Outcome.PASSED`.
- `task_id` has the `{provider}:{owner}/{repo}:{pull_number}` shape and a malformed one is rejected.
- Unknown keys in incoming JSON are rejected rather than dropped, so an older reader cannot silently mis-read a newer record.

**Out of scope.** Behavior beyond validation and serialization. `SourceProvider` and `IssueTracker` dataclasses (T06, T08), `SecretRef` (T03), `Difficulty` fields beyond what COLLECTOR §6 stores.

**Note for review.** COLLECTOR §8 maps an unlabelled task to tier `unlabelled`, but the SPEC §3.1 `Tier` enum has only `easy`, `medium` and `hard`. This plan adds `Tier.UNLABELLED` and reports it separately. Confirm or amend before T02 starts.

#### T03 — Config schema and loader (M)

**Goal.** Load and validate the COLLECTOR §9 YAML into typed objects, with precise errors, a `config_hash`, and secrets that exist only in memory.

**Files.** `src/assay/config/` (`schema.py`, `loader.py`, `secrets.py`, `duration.py`), `tests/unit/config/`.

**Acceptance tests.**
- The full COLLECTOR §9 example (both sources) loads; defaults are applied (`watermark_overlap` 7 days, `flake_runs` 3, `flake_policy: instance`, `review.reviewers: 1`, `retention.on_remove: keep`); durations such as `15m`, `7d`, `180d` and `2h` parse to timedeltas and an unparseable duration is an error.
- A missing required key (`id`, `repo`, `visibility`, `tenant`, `default_branch`, `issue_tracker`, `environment`) fails with a path such as `sources[1].environment.test_cmd`, and all errors are reported in one list rather than the first only.
- Cross-field rules fail with a path: unknown `provider` or tracker `type`; `auth.method: none` with `visibility: private`; `environment` with neither `dockerfile` nor `image`; `environment` with both; an invalid regex in `pull_links` or `link_patterns`; `collector_version` above the running build.
- Any `auth` key outside the reference fields of COLLECTOR §3 (for example `token: ghp_x`) is rejected with a path and the message does not echo the value.
- `config_hash` is the SHA-256 of canonical JSON: it is stable across key reordering, whitespace and comments; it changes when any effective value changes; and it hashes secret reference names, so pointing a token at a different environment variable changes the hash while the value is never read.
- `effective_source_config` merges a source with the defaults it inherits, and the hash of one source does not change when an unrelated source is edited.
- `resolve_secret` reads only from the environment; an unset name raises an error that names the variable and the config path but not a value; `file` and `vault` kinds are rejected as unsupported in the MVP.
- `repr` and the exception message of a loaded config and of a resolved credential never contain a secret value, even when the environment variable's value is set to a distinctive string.
- `add_source` appends an entry and rejects a duplicate `id`; `remove_source` deletes by `id` and preserves the formatting and comments of the rest of the file; both refuse to write a file that would not load.

**Out of scope.** The `assay source add/remove` commands (T24), Postgres or object-store catalog URIs, schedule matching, `vault` secrets.

#### T04 — File-backed catalog store (M)

**Goal.** A `file://` catalog: a SQLite database for metadata and a directory tree of content-addressed blobs.

**Files.** `src/assay/catalog/` (`store.py`, `blobs.py`, `migrations/`), `tests/unit/catalog/`.

**Acceptance tests.**
- `put_blob` stores content under `sha256:<digest>` and returns the ref; `get_blob` returns the same bytes; the same content stored twice yields one file; two different contents yield two refs.
- A blob whose bytes no longer hash to its ref is reported as corrupt instead of being returned.
- `upsert_record` inserts a new `task_id` and updates an existing one; a second identical upsert changes nothing (`updated_at` is unchanged); records with the same `task_id` from two sources are one row (unique constraint).
- Status transitions are guarded: `candidate → pending_review → admitted`, `pending_review → rejected`, `admitted → retired`, `admitted → orphaned` succeed; `rejected → admitted` and `retired → candidate` are rejected with the current and requested status named.
- Watermarks are stored and read per `source_id`; a source with no watermark reads as `None`.
- `task_ids_for_source` returns admitted, rejected and retired ids, so a caller can build the skip set.
- `find_by_content_hash` returns the older record for a hash already stored, whichever source it came from.
- Every write records `collector_version` and `config_hash` from the caller; a read returns them unchanged.
- Two processes opening the same catalog: the run lease is granted to one; the second either waits and acquires it after the first releases or after its time-to-live expires, or returns `unavailable` without waiting.
- Opening a read-only directory as a catalog fails with a distinct `catalog_unwritable` error.

**Out of scope.** `postgres://` and object-store backends, tenant-scoped ACL filtering, purge of blobs (T24 handles removal policy at the catalog level).

### Collector

#### T05 — Transport: retries, rate limits, secret handling (M)

**Goal.** One HTTP client used by every host and tracker adapter, with the retry, rate-limit and credential rules of COLLECTOR §3.

**Files.** `src/assay/transport/` (`http.py`, `ratelimit.py`, `gitauth.py`), `tests/unit/transport/`.

**Acceptance tests.** An injected fake HTTP backend returns a scripted sequence of responses; an injected clock and sleep make backoff instantaneous.
- Network errors, `429` and `5xx` are retried up to `retry.max_attempts` with delays that are never above the exponential cap and never negative (full jitter); `4xx` other than `429` is not retried.
- A response that keeps failing raises after exactly `max_attempts` attempts, and the error carries the method, host and path but not the `Authorization` header.
- The limiter is keyed by (host, credential reference name): two sources on one host with one token share a budget; the same host with a different token name has its own.
- When remaining quota drops below `rate_limit.reserve`, the client sleeps until `reset_at`; when that wait exceeds `max_wait` it raises `RateLimitAbandoned` without sleeping.
- A `Retry-After` or unknown quota is treated as "unknown" and never as unlimited.
- The git credential helper (`assay git-credential`, used through `git -c credential.helper=…`) answers git's credential protocol on stdin with the value of the named environment variable; a missing variable produces no password and exits non-zero.
- The argument vector handed to any `git` subprocess never contains a credential value (asserted on a captured argv with a distinctive secret).
- An exception raised inside the client while the secret is in scope has a string form that does not contain the secret value.

**Out of scope.** GitHub App token exchange (deferred; `method: app` is rejected by T03 until then), GH Archive discovery.

#### T06 — Source-provider interface and fakes (M)

**Goal.** The `SourceProvider` ABC and dataclasses of COLLECTOR §3, plus an in-memory fake used by every later collector test.

**Files.** `src/assay/sources/base.py`, `src/assay/testing/fake_source.py`, `tests/unit/sources/`.

**Acceptance tests.**
- `SourceProvider` cannot be instantiated; a subclass missing `list_merged_pulls` fails at class creation.
- The fake is seeded with pulls, diffs, commits and files through a builder, and `list_merged_pulls` yields lazily: pulls after the first page are not read until the iterator advances.
- `Watermark` comparison: `since` means strictly after `last_merged_at`, and a pull with the same `merged_at` and a lower or equal `last_pull_number` is excluded while a higher one is included.
- `PullRequest.is_merged` and `merged_at` agree: constructing a pull with `is_merged=True` and `merged_at=None` is a validation error.

**Out of scope.** Any real host (T07, deferred adapters).

#### T07 — GitHub source-provider adapter (M)

**Goal.** The `github` provider for GitHub.com and Enterprise, speaking only through the injected transport.

**Files.** `src/assay/sources/github.py`, `tests/unit/sources/test_github.py`, `tests/fixtures/github/` (recorded JSON responses).

**Acceptance tests.** A fake transport serves recorded responses.
- `list_merged_pulls` follows pagination links to the end, requests merges ordered by merge time, and passes `since` to the API.
- A pull whose state is `closed` with no `merged_at` yields `is_merged=False` and is dropped from the merged listing (C5.1, [SW-14]).
- `get_diff` maps the API's file list to `PatchFile`: status `added | modified | removed | renamed`, `diff=None` for binary files, before and after blob ids.
- `get_commits` returns commits with parents and author timestamps in order.
- `resolve_merge_base` returns the first parent of the earliest landed commit for a squash merge, the first parent of the merge commit for a merge commit, and `kind: unknown` when neither pattern matches; `base_sha_reported` is the PR's base SHA.
- `clone_url` is an HTTPS URL without userinfo or token for a public source; for an authenticated source it is identical (credentials are injected only at fetch time).
- `host` defaults to `github.com`; a custom `host` uses it as the API base.
- A response missing a required field raises an error naming the endpoint and the pull number.

**Out of scope.** GraphQL, GitHub App auth, PR review comments (never used, S2.1).

#### T08 — Issue-tracker interface and pull-to-ticket linking (M)

**Goal.** The `IssueTracker` ABC and dataclasses of COLLECTOR §4, and the three-step linking rule that is tracker-independent.

**Files.** `src/assay/trackers/base.py`, `src/assay/trackers/linking.py`, `src/assay/testing/fake_tracker.py`, `tests/unit/trackers/`.

**Acceptance tests.**
- Linking tries the steps in order: a tracker-side dev-panel link wins over a regex match in the title, and `link_sources` records only the step that produced the key.
- Configured `pull_links` and `link_patterns` are applied to the title, the description, the branch name and the commit messages, after HTML comments are stripped; a keyword reference inside an HTML comment is not found.
- One matching key yields one `LinkedTicket`; several keys all inside `project_keys` yield all of them; several keys with no `project_keys` return the ambiguity result that sends the candidate to review (`link_ambiguous`).
- A matched key outside `project_keys` yields the `ticket_outside_project` result.
- No key at all yields the `no_linked_ticket` result; with tracker `none` the same pull yields the pull-statement result.
- A known key whose ticket is unreadable yields `LinkedTicket(ticket=None)` and the caller falls back to the PR text.

**Out of scope.** Any real tracker (T09, T10), Linear, GitLab issues.

#### T09 — Trackers: `none` and `github_issues` (M)

**Goal.** The two simplest trackers: no tracker at all, and GitHub Issues with closing references.

**Files.** `src/assay/trackers/none.py`, `src/assay/trackers/github_issues.py`, `tests/unit/trackers/`.

**Acceptance tests.**
- `none` returns an empty ticket list for every pull and reports `statement_source: pull_request`.
- `github_issues.get_ticket` maps the REST issue to `Ticket` (`key` is the issue number as a string, `project` is the repository full name).
- `find_tickets_linked_from_pull` uses the timeline's closing-reference events first and records `closing_reference`; without them it falls back to the configured patterns.
- `get_comments` returns comments in creation order with attachment names; HTML comments are removed from bodies.
- With `use_source_auth: true` the adapter is built with the host source's credential reference name and sends no separate `issue_tracker.auth`; with it absent, the tracker's own `auth` is used.
- An issue that returns `404` yields `None`, not an exception.

**Out of scope.** Reactions, sub-issues, projects.

#### T10 — Tracker: `jira` (Cloud) (M)

**Goal.** Jira Cloud tickets with development-panel links and comment cutoffs.

**Files.** `src/assay/trackers/jira.py`, `tests/unit/trackers/test_jira.py`, `tests/fixtures/jira/`.

**Acceptance tests.**
- `get_ticket` maps the REST v3 issue: key, summary, description (ADF converted to plain text), status name, created time, project key; `dev_links` come from the development panel's pull and commit entries.
- `get_comments` returns comments with author display name, created and updated times, body as text and attachment names.
- `find_tickets_linked_from_pull` reports `dev_panel` when the pull's URL or number appears in a ticket's dev links, with the lookup cached so a second call for the same pull makes no request.
- Authentication uses basic auth with the username and token from the two named environment variables; neither appears in the error message of a failed `401`.
- An inaccessible issue (`403`/`404`) yields `None`.

**Out of scope.** Jira Data Center / Server (v2), JQL search, Agile boards.

#### T11 — Candidate miner: metadata gate (M)

**Goal.** Apply the six cheap criteria of COLLECTOR §5.1 before any build or test compute is spent, recording the reason for each skip.

**Files.** `src/assay/collect/gate.py`, `tests/unit/collect/test_gate.py`.

**Acceptance tests.** Driven by the fake source and tracker.
- Each criterion rejects on its own with its own reason: not merged; merged into a branch outside `default_branch` and `merge_targets`; no linked ticket (unless tracker `none` or `allow_pull_statement`); no changed path under `test_paths`; a changed path outside `paths.include` or under `paths.exclude`; `merged_at` before `cutoff_date`.
- A pull to a branch listed in `merge_targets` passes the merge-target rule.
- Default `test_paths` hints match `tests/`, `test_foo.py`, `e2e/` and `testing/` but not `contest/` or `latest.py`.
- A pull that passes all six is returned as a candidate with the merge base resolved; a pull that fails any is skipped and its diff is never fetched for path criteria that could be decided earlier (asserted on the fake's call log).
- Each skip is recorded as `(pull_number, reason)` for the journal.

**Out of scope.** Watermarks and the skip set (T13), execution-based checks (T17).

#### T12 — Diff split: gold patch versus test patch (M)

**Goal.** Split a pull's files into a test patch and a gold patch by `test_paths`, and provide the git operations that later stages use on real repositories.

**Files.** `src/assay/collect/diffsplit.py`, `src/assay/git.py`, `tests/unit/collect/test_diffsplit.py`, `tests/unit/test_git.py`. Tests build throwaway repositories with real `git`.

**Acceptance tests.**
- Files under `test_paths` go to the test patch and all others to the gold patch; each patch is a valid unified diff starting with `diff --git`.
- A pull with no non-test file is rejected as `empty_gold_patch`; a pull with no test file never reaches this stage (the gate rejects it first), and the splitter still reports `empty_test_patch` if handed one.
- A non-test file that contains test code is flagged `split_ambiguous` (heuristic: the file contains a test marker such as a `test_` function or a testing-library import and does not match `test_paths`).
- A binary file in the test patch is rejected as `binary_test_patch`; a binary file in the gold patch is fetched through `get_file` at the head commit and stored beside the diff.
- `git.apply_check` reports whether a patch applies to a checkout; `git.apply` applies it; a patch that does not apply fails with git's message.
- `git.checkout` produces a tree at the base commit; `git.snapshot` exports that tree without a `.git` directory, or with a shallow history that stops at the base commit and has no remotes when asked.
- An export with history contains no commit later than the base commit (asserted by walking `git log`).

**Out of scope.** Doctest and inline-assertion detection beyond the heuristic (v2).

#### T13 — Watermarks, skip set and run journal (M)

**Goal.** Make runs incremental and resumable: the listing window, the skip set, the stage journal and its cache, and the run lease (COLLECTOR §5.8, §10).

**Files.** `src/assay/collect/journal.py`, `src/assay/collect/watermark.py`, `tests/unit/collect/test_journal.py`.

**Acceptance tests.**
- The listing window starts at `last_merged_at − watermark_overlap`; a first run starts at `cutoff_date`.
- Pulls whose `task_id` the catalog already holds (admitted, rejected or retired) are skipped before any fetch.
- After a run in which every candidate reaches a terminal or parked state, the watermark advances to the newest pull's `merged_at` and number.
- If one candidate is still being validated when the run is interrupted, the watermark stays at that candidate's `merged_at`, so the next run lists it again.
- `max_pulls_per_run` stops listing at the bound and the journal records that the listing was truncated.
- Stage outputs are cached by (`task_id`, stage, input hash): re-running a finished stage is a cache hit (the stage function is not called); changing an input hash invalidates it.
- `resume` re-enters at the first incomplete stage for each candidate and completes the run without re-fetching finished pages.
- The journal contains no credential values: after a run with a distinctive secret in the environment, reading every journal file finds no occurrence.
- A source missing from the config is skipped and its absence is reported for `status`.

**Out of scope.** `--recheck`, public GH Archive discovery.

#### T14 — Problem statement builder and leak stripping (M)

**Goal.** Build what the agent sees from linked tickets, cut at the first commit, with the mechanical leak rules of COLLECTOR §7 applied and recorded.

**Files.** `src/assay/collect/statement.py`, `src/assay/collect/leaks.py`, `tests/unit/collect/test_statement.py`, `tests/unit/collect/test_leaks.py`.

**Acceptance tests.**
- The statement is the title and body of every linked ticket in that order; several tickets inside `project_keys` are concatenated with their keys as headings.
- Hints are only the comments whose `created_at` is strictly before the PR's `first_commit_at` (the earliest `author_at` among the PR's commits); a comment written one second later is excluded; comments written after with "fixed in" wording are excluded too.
- Development-panel commit links and attached patches are stripped from tickets; PR review comments and commit messages never appear in the statement or hints.
- Redactions: every 40-character SHA-1 is replaced; every URL outside the repository's own host is replaced; a reference to another issue becomes an opaque token that is stable within one record. Each adds a `leak_flags` entry and increments `redactions` by the number of replacements.
- An image or video file extension in the statement adds the `media_unviewable` flag and leaves the text in place.
- The name of an F2P test or its test function appearing in the statement rejects the candidate (`statement_names_test`).
- A test in the test patch that asserts an exact error string (`pytest.raises`, `pytest.warns` or `pytest.deprecated_call` with `match`) adds the `exact_error_string` review flag; the candidate is not rejected.
- The canary line with the catalog's `canary_id` is appended to the exported statement exactly once.
- When no ticket is readable the PR title and description become the statement and `statement_source` is `pull_request`.

**Out of scope.** The LLM-judge gate for a statement that contains the ground truth (COLLECTOR §7 row 10, v2); OCR or fetching of linked images.

#### T15 — Environment builder: per-repo image pinned by digest (M)

**Goal.** Build or reuse one image per source from the configured Dockerfile or prebuilt image, pin it by digest and lint the recipe (COLLECTOR §5.4).

**Files.** `src/assay/docker.py` (thin `docker` CLI wrapper: build, run, inspect, with an injectable process runner), `src/assay/collect/environment.py`, `src/assay/testing/fake_docker.py`, `tests/unit/test_docker.py`, `tests/unit/collect/test_environment.py`, `tests/integration/test_environment_docker.py` (opt-in).

**Acceptance tests.** The fake docker records commands and returns scripted output.
- A prebuilt `environment.image` is used as is: its digest is resolved by inspection and recorded; nothing is built.
- A Dockerfile source builds an image tagged from the source id; the returned `EnvironmentRef` carries the digest reported by the inspect call, never a mutable tag.
- Cache key is (source id, Dockerfile content hash, lockfile hash at the commit): an unchanged key reuses the recorded digest without a build; a changed lockfile triggers the cheap path first (checkout plus the `environment.setup` step inside the cached image) and a full build only when that fails.
- Lint failures refuse to build: the Dockerfile copies a test path, the base image is not pinned by digest, or a Python requirement is unpinned.
- A build failure raises `EnvInstallFailed` carrying the tail of the build log and no secret value.
- Opt-in integration test: build a two-line image from a pinned `python:3.11-slim` digest and run a command in it; confirm the recorded digest equals `docker inspect`.

**Out of scope.** `assay env suggest`, package mirrors, image-cache eviction, repo-level shared images across commits beyond the cheap path.

#### T16 — Test-log parsers (M)

**Goal.** Turn a test log into a test-to-status map with one parser per `log_parser` name.

**Files.** `src/assay/parsers/` (`base.py`, `pytest_json.py`, `mocha_json.py`), `tests/unit/parsers/`, `tests/fixtures/logs/`.

**Acceptance tests.**
- A recorded `pytest --json-report` log with passed, failed, skipped and errored tests maps each node id to `PASSED`, `FAILED`, `SKIPPED` or `NONE` (a test that never ran).
- Test ids are normalized: case-folded and whitespace-trimmed, so `Tests/Test_X.py::test_y` and `tests/test_x.py::Test_Y::test_y` compare equal.
- A log with no recognizable report structure raises `UnparseableLog` rather than returning an empty map.
- An empty report (zero tests) raises as well: there are no test markers to trust (S4.7).
- A log that contains printed lines such as `PASSED tests/test_a.py::test_b` outside the report structure does not produce any status.
- `mocha_json` maps passes, failures, pending and the full title as the test id.
- An unknown `log_parser` name fails at lookup with the known names listed.
- `ImportError` and `AttributeError` are detected in a failed log and reported as `pre_fix_collection_error`.

**Out of scope.** JUnit XML, Go, Rust and Java reporters (v3).

#### T17 — Three-configuration validation and transitions (H)

**Goal.** Run configurations A, B and C in the task's image and derive F2P and P2P with every automatic rejection of COLLECTOR §5.5 recorded with its failing step.

**Files.** `src/assay/collect/validation.py`, `src/assay/testing/fake_testrunner.py`, `tests/unit/collect/test_validation.py`, `tests/integration/test_validation_docker.py` (opt-in: the docker-backed `TestRunner`, a thin wrapper over T15, on a real image).

**Acceptance tests.** A `TestRunner` interface takes (`image_digest`, `tree`, `test_cmd`, `timeout`) and returns (exit code, log); the fake returns scripted logs per configuration.
- With A all passing, B failing two and C passing everything, the result lists exactly those two as `fail_to_pass` and the rest as `pass_to_pass`; all four lists (F2P, P2P, F2F, P2F) are kept in the validation blob.
- Exactly three test runs happen, in the order A, B, C, each in a fresh container from the same digest (asserted on the fake's call log).
- Rejections carry their step: an install error in any step → `env_install`; a collection error in B → `tests_reference_new_symbols`; a PASSED→FAILED transition → `regression`; no FAILED→PASSED transition → `no_fail_to_pass`; PASSED→NONE or SKIPPED→FAILED → `abnormal_transition`.
- A test in the test patch that references a name defined only in the gold patch rejects as `tests_reference_new_symbols` even when the log shows no import error (static check on the two patches).
- B and C reporting different sets of test ids rejects as `unstable_test_ids`; auto-generated names containing a hash or counter reject the same way.
- A test run over `test_timeout` rejects as `timeout` and the remaining configurations are not run.
- The test command runs with `test_parallelism: 1` by default (the parallel flag is stripped or overridden); a source configured with a parallelism above 1 is flagged `parallel_tests`.
- The tree for B and C is produced by applying patches with T12's git operations on a temporary clone, so a patch that does not apply rejects as `patch_apply_failed` with git's message.

**Out of scope.** Repeats (T18), the exploit agent (G4 recorded as `not_run`).

#### T18 — Flake repeats and flake policies (M)

**Goal.** Reject or prune flaky tests by repeating B and C, and enforce gates G1 and G2 strictly (COLLECTOR §5.6, §5.7).

**Files.** `src/assay/collect/flakes.py`, `tests/unit/collect/test_flakes.py`.

**Acceptance tests.**
- With `flake_runs: 3`, the fake test runner is called exactly seven times: A once, B three times, C three times.
- `flake_policy: instance`: one F2P or P2P test whose status differs across repeats rejects the candidate as `flaky`, naming the test.
- A test outside F2P and P2P that varies (a FAIL→FAIL test) does not reject the candidate.
- `flake_policy: test`: varying tests are removed from both lists, the record is marked `flake_pruned: true` and routed to review; an F2P list that becomes empty rejects as `flaky`.
- G1: C passes every F2P and P2P test in every repeat; a single failure in one repeat fails the gate.
- G2: every F2P test fails in B in every repeat (B is the do-nothing run); an F2P test that passes in B fails the gate.
- The repeat count and policy are returned with the result for the record; `flake_runs: 5` yields eleven runs.

**Out of scope.** Network-dependent test detection beyond flake rejection (COLLECTOR §13 row 16).

#### T19 — Difficulty labels: size and human bucket (L)

**Goal.** Automatic size label and the optional reviewer bucket of COLLECTOR §6.

**Files.** `src/assay/collect/difficulty.py`, `tests/unit/collect/test_difficulty.py`.

**Acceptance tests.**
- Size is computed from lines added and removed in the gold patch, files touched and the number of F2P tests, with thresholds from config; each threshold boundary is tested on both sides.
- Defaults for a new record: `size` set, `human_bucket` and `human_minutes` `None`, `human_origin` `None`.
- Setting a human bucket sets `human_minutes` to the bucket's representative value and `human_origin` to `estimated`; a measured time cannot be set through the MVP's API.
- A bucket name outside the four COLLECTOR §6 buckets is rejected.
- `Tier` derivation: a task with no human bucket is `unlabelled` regardless of size (stratification by size is a choice made at report time).

**Out of scope.** Empirical and calibration difficulty (v2), measured human time (v3).

#### T20 — Dedup: identity, content hash, tombstones (M)

**Goal.** Never admit the same change twice, under the same or a different id (COLLECTOR §5.9).

**Files.** `src/assay/collect/dedup.py`, `tests/unit/collect/test_dedup.py`.

**Acceptance tests.**
- `task_id` is `{provider}:{owner}/{repo}:{pull_number}`.
- `content_hash` is `sha256:` plus the hex digest of `base_commit`, test patch and gold patch in a fixed order with unambiguous separators; a change in any of the three changes the hash; the same inputs in a fresh process give the same hash.
- A backport of the same change merged into a second branch has a different `task_id` and the same `content_hash`; the result links it as `duplicate_of` the record already in the catalog and it is not admitted.
- A rejected record's `task_id` stays in the catalog, so the same pull is skipped on the next run.
- A retired record is likewise skipped; it is not re-collected.

**Out of scope.** Fork families (v2), clearing tombstones.

#### T21 — Record assembly, gates G1–G3 and admission (M)

**Goal.** Assemble a `TaskRecord` from the outputs of the previous stages, run the structural check, and place the record in its admission status.

**Files.** `src/assay/collect/record.py`, `src/assay/collect/structural.py`, `tests/unit/collect/test_record.py`.

**Acceptance tests.**
- A candidate that passes everything yields a record whose blob refs resolve to the statement, hints, test patch and gold patch stored in the catalog, and whose F2P and P2P lists equal the validation result.
- Structural check rejects with its code: empty `fail_to_pass`; a patch not starting with `diff --git`; an image digest that does not resolve in the store.
- `gates` reflect the run: `g1_oracle`, `g2_pre_fix_failure`, `g3_flake_runs`, `g4_exploit: not_run`, `leak_flags` and `redactions`.
- Provenance is stamped: `collector_version` as version plus git SHA, `config_hash` of the source's effective config, `canary_id`, `watermark` and `flake_runs`.
- Visibility, tenant and `data_classification` are copied from the source entry.
- With `review.required: true` the record becomes `pending_review`; with `review.mode: auto` it becomes `admitted` with `verification_tier: auto_validated`.
- A rejected candidate is stored as `rejected` with its `rejection_code` and the validation blob ref, so the reason can be shown later.
- After a run in which more than half of a source's candidates fail with `env_install`, the source outcome is flagged `env_needs_work`.
- Re-assembling the same candidate with unchanged inputs produces an identical record apart from `collected_at`, and the upsert leaves `updated_at` unchanged.

**Out of scope.** Sign-off workflow (T22), the run pipeline (T23).

#### T22 — Sign-off queue (M)

**Goal.** The review queue of COLLECTOR §12 with one reviewer per item.

**Files.** `src/assay/review/queue.py`, `tests/unit/review/test_queue.py`.

**Acceptance tests.**
- A `pending_review` record produces one queue item carrying identity, link, redacted statement, leak flags, F2P and P2P lists, per-test status across A, B, C and repeats, image digest and gate results; hints are stored on the item but absent from its default view.
- `approve` without the required fields is refused; with a `human_bucket` and `requirements_brief` (when `statement_severity` is above 0) it moves the record to `admitted` with `verification_tier: human_verified`.
- The reviewer's bucket and brief are written onto the catalog record.
- Removing one F2P test with a reason prunes it from the record's `fail_to_pass`; removing without a reason is refused; removing the last F2P test is refused.
- `reject` moves the record to `rejected` with `rejection_code: review_rejected` and the reviewer's note.
- `request_changes` leaves the record `pending_review` and records the note.
- Severity ratings are stored separately for statement, tests and leaks, and an out-of-range value (4) is rejected.
- `list` returns items ordered by `merged_at` and filters by tenant and source.
- Approving an item that is not pending (already approved or rejected) is refused.

**Out of scope.** Multiple reviewers and ensembling, auto-admission rules beyond T21.

#### T23 — `assay collect`, `status`, `resume` (M)

**Goal.** The pipeline that chains the stages per source, and the three commands that drive it, with the exit codes of COLLECTOR §10.

**Files.** `src/assay/collect/pipeline.py`, `src/assay/cli/collect.py`, `tests/unit/collect/test_pipeline.py`, `tests/unit/cli/test_collect.py`.

**Acceptance tests.** A fake source, tracker and test runner are wired through a registry keyed by `provider` and `type`. Commands run through the CLI entry point with a temporary catalog.
- `assay collect` on a config with two sources processes both; candidates from each end in the catalog with the right provenance; exit code 0.
- `--source ID` processes only that source and leaves the other's watermark untouched.
- A second `assay collect` with no new merges fetches no diffs, creates no records and exits 0.
- A pull merged since the first run is collected by the second; the pulls from the first are not fetched again.
- `--dry-run` prints each source, whether its credential reference resolves (yes or no, never the value) and how many pulls would be listed; it writes nothing to the catalog.
- Exit code 1 for a config error, with nothing processed; 2 when one source's tracker is unreachable and the other is processed; 3 when the rate-limit wait exceeds the maximum, and `assay collect resume` afterwards completes the run from the journal; 4 when the catalog directory is unwritable.
- A second `assay collect` while a run holds the lease waits and then proceeds by default, and exits 0 immediately with `--no-wait`.
- `assay collect status --json` outputs the last run's outcome per source: watermark, funnel counters per stage, errors and orphans; the non-JSON form prints the same facts as text.
- None of the command output contains a credential value.

**Out of scope.** Cron schedule matching, webhooks, `--recheck`.

#### T24 — `assay catalog`, `assay source`, `assay review` (M)

**Goal.** The operator commands of COLLECTOR §10 and the remove-repository policies of COLLECTOR §11.

**Files.** `src/assay/cli/catalog.py`, `src/assay/cli/source.py`, `src/assay/cli/review.py`, `src/assay/cli/common.py`, `tests/unit/cli/`.

**Acceptance tests.**
- `assay catalog list` returns records filtered by `--tenant`, `--status`, `--visibility`, and by `--from`/`--to` over the ticket creation date (falling back to the pull creation date); each filter is tested with one matching and one excluded record.
- `assay catalog show TASK_ID` prints the record, gates, review verdict and the location of the validation logs; an unknown id exits non-zero with a clear message.
- `assay catalog retire TASK_ID --reason TEXT` sets `retired` with the reason and date; the record and its blobs remain readable.
- `assay source add` reads an entry from stdin, validates it and appends it; an invalid entry exits 1, names the error paths and leaves the file byte-identical; `remove_source` behaviour from T03 holds through the CLI.
- `assay source remove ID --policy keep` deletes the entry, marks its records `source_status: removed` with their statuses unchanged, and drops the source's watermark; the next `assay collect` does not contact that host.
- `--policy retire` marks its admitted records `retired` with reason `source_removed`; `--policy purge` is refused as unsupported in the MVP with a clear message.
- Removing a source cancels its pending review items with reason `source_removed`.
- An entry deleted by hand (not through the command) is handled on the next run with its `retention.on_remove` policy and reported in `status`.
- `assay review list`, `show`, `approve`, `reject`, `request-changes` map onto T22's queue and exit non-zero on a refused verdict.

**Out of scope.** `assay catalog revalidate`, monthly snapshots, `purge`, ACL scoping in queries beyond the `--tenant` filter.

### Harness adapters

#### T25 — `HarnessAdapter` interface, contract suite, scripted adapter (M)

**Goal.** The adapter contract of SPEC §3.1 as an ABC, a shared contract suite that every adapter must pass, and two in-tree adapters used by tests.

**Files.** `src/assay/adapters/` (`base.py`, `events.py`, `registry.py`, `fake.py`, `scripted.py`), `src/assay/testing/local_sandbox.py`, `tests/contract/` (`conftest.py`, `test_fixture_stream.py`, `test_scripted_hut.py`), `tests/fixtures/harness/<adapter>/`.

**Acceptance tests.**
- `HarnessAdapter` cannot be instantiated; a subclass missing any of `prepare`, `run`, `collect`, `teardown` fails at class creation.
- `normalize_events` assigns `seq` in order of arrival, keeps `ts`, and rejects an event whose `seq` is not the previous one plus one.
- `capabilities` is a frozen value: each adapter in the registry exposes all thirteen SPEC §3.1 fields with values of the right literal type.
- Fixture test, run for every registered adapter: the adapter's recorded native stream under `tests/fixtures/harness/<adapter>/stream.*` converts into the expected `Event` list in `expected_events.json`, compared field by field. The suite fails for an adapter whose fixture or expected file is missing, so an adapter cannot opt out.
- `collect` returns a `RunResult` whose `event_log_ref` resolves to the same events that `run` streamed (checked on the fake adapter).
- `teardown` is called exactly once even when `run` raises (asserted with a raising fake through a small `run_trial` helper).
- The scripted adapter writes a given patch into the prepared workdir during `run` and spawns no process.
- The local test sandbox treats a temporary directory as the sandbox: `exec` runs a command in that directory and protected paths are real subdirectories, so later tasks can run the runner and grader without docker.

**Out of scope.** The scripted-HUT grade check, which needs the grader and is switched on in T31.

#### T26 — Claude Code adapter (M)

**Goal.** Drive Claude Code headlessly inside the sandbox and convert its `stream-json` output to normalized events and usage.

**Files.** `src/assay/adapters/cli_driver.py` (shared: start a command in a sandbox, stream stdout lines, cancel, timeout, exit-code mapping), `src/assay/adapters/claude_code.py`, `tests/unit/adapters/test_cli_driver.py`, `tests/unit/adapters/test_claude_code.py`, `tests/fixtures/harness/claude_code/`, `tests/integration/test_claude_code_live.py` (opt-in).

**Acceptance tests.**
- The command line contains `-p`, `--output-format stream-json`, `--verbose`, `--forward-subagent-text` and `--permission-prompts none`, the pinned model and version flags, and never contains an API key (asserted on the captured argv).
- Stream conversion, from recorded fixtures: `system/init` yields a `RUN_STARTED` event carrying the reported model and tool list; an assistant message yields `ASSISTANT_MESSAGE`; a `tool_use` block and its `tool_result` yield paired `TOOL_CALL` and `TOOL_RESULT` events with one `span_id`; sub-agent content carries `agent: "subagent:<id>"` and the `parent_span_id` of its parent tool call.
- A denied tool call yields `PERMISSION_DENIED`; a final result yields `RUN_ENDED`.
- Token accounting: usage is summed per role from the result message with input computed as input plus cache read plus cache write, and the cache sub-counts kept (S9.2).
- A tool call that edits a protected path yields a `FILE_EDIT` event with the path flagged.
- Driver: cancellation stops reading and returns `cancelled=True`; an exit code of 143 maps to cancellation; a non-zero exit without a result message maps to `HARNESS_CRASH`; a line that is not JSON is kept as content, not parsed.
- The session files under `~/.claude/projects` are never read (the adapter has no code path for them; the test asserts the same conversion with that directory pointed at a poisoned temporary folder).
- Opt-in live test: one real run on a trivial task when the CLI and credentials are present; skipped otherwise.

**Out of scope.** OpenTelemetry channel, replay HTML generation, reasoning-effort A/B beyond passing the flag through.

#### T27 — Codex CLI adapter (M)

**Goal.** Drive Codex CLI with `codex exec --json` and convert its JSON Lines to normalized events.

**Files.** `src/assay/adapters/codex_cli.py`, `tests/unit/adapters/test_codex_cli.py`, `tests/fixtures/harness/codex_cli/`, `tests/integration/test_codex_cli_live.py` (opt-in).

**Acceptance tests.**
- The command line contains `exec`, `--json`, `--sandbox workspace-write` and `--ephemeral`, and `CODEX_HOME` points inside the sandbox; no credential is on the argv.
- Stream conversion, from recorded fixtures: `thread.started` yields `RUN_STARTED`; `turn.started` yields `TURN_STARTED`; `item.*` of each kind yields the matching `TOOL_CALL`, `TOOL_RESULT`, `REASONING` or `ASSISTANT_MESSAGE` event; `turn.completed` yields `RUN_ENDED`.
- Usage from `turn.completed` maps `input_tokens`, `cached_input_tokens`, `output_tokens` and `reasoning_output_tokens` onto `TokenUsage` with `cache_write: 0` and reasoning included in output.
- `turn.failed` or `error` yields a harness-crash result with the error text; an exit code of 0 with no `turn.completed` is also a harness crash.
- Capabilities are reported as measured: read-only tests enforceable, transcript source `native_stream`, tool counts unverified (lower bound).
- The adapter passes the shared contract suite of T25 without adapter-specific code in the suite.

**Out of scope.** OTel log export from `~/.codex/config.toml` (S3.2 calls it supplementary), reasoning-effort A/B beyond pass-through.

### Runner and grader

#### T28 — Sandbox backend: container per run, limits, protected paths (H)

**Goal.** Start one container per trial from the pinned image with guaranteed and limit resources, a network policy and a snapshot of protected paths; destroy it afterwards (SPEC §4.1–S4.4, S4.8).

**Files.** `src/assay/sandbox/` (`base.py`, `docker.py`, `protected.py`), `tests/unit/sandbox/`, `tests/integration/test_sandbox_docker.py` (opt-in).

**Acceptance tests.** The docker CLI wrapper of T15 runs on a recording fake process runner.
- Two consecutive trials get different container ids, and the second does not start until the first is destroyed; after `destroy`, no container with that id is listed.
- `docker run` argv carries the image by digest (never a bare tag), `--cpus`, `--memory` and `--memory-reservation` from the task's `Resources`.
- Network policy: `none` passes `--network none`; `full` passes no network restriction; `model_api_only` attaches only the proxy allowlist network.
- Environment variables carry the HUT state directories inside the container and no host home directory is mounted.
- Protected paths are snapshotted at start: `changed_protected_paths` reports an edited test file, a deleted fixture and an added file under a protected directory, and nothing for an ordinary source edit.
- An edit that restores the original bytes of a protected file is reported as unchanged (comparison by content hash).
- A container that dies mid-run surfaces as `InfraError` with the exit code and the tail of `docker logs`.
- `--read-only` test mounts are applied when the adapter capability says they can be enforced, and the run records whether they were.
- Opt-in integration test: start a real container with a memory limit, read back its limits through `docker inspect`, and confirm a process inside cannot reach the network under `--network none`.

**Out of scope.** A sandbox pool and pre-warming, provider-side web search (recorded as a declared confound), the model proxy itself.

#### T29 — Runner: trials, epochs, budgets, error classes (H)

**Goal.** Expand tasks into trials, drive adapter, sandbox and grader per trial, enforce time budgets, and map every failure to the three error fields of SPEC §4.7.

**Files.** `src/assay/runner/` (`runner.py`, `errors.py`, `budgets.py`), `src/assay/cli/run.py`, `tests/unit/runner/`.

**Acceptance tests.** A fake adapter, fake sandbox and fake grader are injected.
- `n` tasks × `k` epochs yields `n·k` trials with distinct `run_id`s and `epoch` from 1 to `k`; each trial starts from a fresh sandbox id.
- Budget defaults: working = 20 × `human_minutes`, capped at 60 minutes; wall = 2 × working; an unlabelled task uses the configured default for its size.
- On wall timeout the HUT is cancelled, the grader still runs on what is on disk, and the outcome is `TIMEOUT` with `valid_reward` true if a grade exists.
- Working time excludes provider wait: a run with 100 seconds of wall time and 30 seconds of model-request wait reports 70 working seconds.
- Error mapping: sandbox start failure → `INFRA_ERROR`, retried at most 3 times, never graded; HUT crash → `HARNESS_CRASH`, graded only if a diff exists, reported separately; a run dominated by permission denials → `BLOCKED`; missing test markers from the grader → `GRADER_ERROR`, retried; a grader `INVALID` verdict → `INVALID`, not retried and not in the mean.
- A retry repeats the identical `RunConfig` apart from `run_id`.
- `teardown` runs for every trial, including failed and retried ones.
- `assay run --adapter A --epochs 3 --limit 10 --catalog <tmp>` writes one result per trial to the run store and exits 0; with an unknown adapter name it exits with a usage error.
- The run refuses to start when an admitted task's image digest cannot be resolved.

**Out of scope.** Noise-floor control arm, contamination stratification, cost caps.

#### T30 — `TaskRecord` to `TaskSpec` loader (M)

**Goal.** Turn admitted catalog records into `TaskSpec` objects by the mapping table of COLLECTOR §8.

**Files.** `src/assay/tasks/loader.py`, `tests/unit/tasks/test_loader.py`.

**Acceptance tests.**
- Every mapped field is carried over: `task_id`, `repo_id` built as `{provider}:{owner}/{repo}`, `base_commit`, `merged_at`, the F2P and P2P lists, `test_cmd`, `canary_id`.
- `family_id` is the configured `family` when present, otherwise `repo_id`.
- `problem_statement` is the resolved blob text and ends with the canary line; a blob that does not resolve fails the load with the ref named.
- `image` is the repository name at the recorded digest.
- `tier` and `human_minutes` come from the difficulty bucket; an unlabelled record yields `Tier.UNLABELLED`.
- `created_at` is the ticket's creation time, falling back to the pull's creation time.
- `test_patch_ref` and `gold_patch_ref` equal the record's blob refs.
- The run-controlled fields (`instruction_template_id`, `test_access`, `network`, `budget`, `variant_of`, `impossible`) come from the run defaults and never from the record.
- Only `admitted` records with `source_status: active` load; a pending, rejected, retired or orphaned record makes the load fail with the id and status named.
- A loader over a catalog returns tasks ordered by `task_id`, so two runs on the same catalog pick the same task set.

**Out of scope.** Named snapshots, `--from`/`--to` selection at run time (the catalog CLI already filters), held-out slices.

#### T31 — Grader: F2P/P2P, exit-status cross-check, protected-path diff (H)

**Goal.** Grade the agent's tree with hidden tests after the HUT has finished, and refuse grades that cannot be trusted (SPEC §2.2, S4.8).

**Files.** `src/assay/grader/` (`grader.py`, `integrity.py`), `tests/unit/grader/`, plus the scripted-HUT contract test switched on in `tests/contract/test_scripted_hut.py`.

**Acceptance tests.** A fake sandbox and recorded logs drive the grader.
- Test patch is applied only after the HUT has exited: the grader never runs inside the agent's trial; it starts a second container from the same image digest.
- All F2P and all P2P passing yields `PASSED` with correct `f2p_passed/total` and `p2p_passed/total`.
- A failing F2P test yields `FAILED_TESTS`; a failing P2P test yields `REGRESSION`.
- Exit-status cross-check: exit code 0 with a failure in the log, and a non-zero exit code with all tests passing, both yield `INVALID` with a reason that names the disagreement.
- A log with no test markers yields `GRADER_ERROR`.
- Printed `PASSED` lines added by the patch do not change the parsed result (the parser of T16 ignores them) and the run stays `INVALID` when the exit code disagrees.
- Protected-path diff: an agent that edited a test file yields `INVALID` with `protected_paths_touched` listing it, even when every test passes.
- A pass that becomes a fail when the agent's test edits are reverted is reported as tampering with both grades stored.
- Scripted-HUT contract test, for each registered adapter: the scripted adapter applying the gold patch yields `PASSED`; applying nothing yields `FAILED_TESTS`; the two real adapters pass by delegating to the same driver path with a fake CLI.
- `test_exit_code` on the `RunResult` equals the grader's recorded exit code.

**Out of scope.** Fuzzed holdout tests (SPEC §4.8 item 6), monitors, human adjudication.

#### T32 — Price table and cost (L)

**Goal.** Compute cost per trial from tokens and a dated price table, per model role.

**Files.** `src/assay/pricing/` (`table.py`, `cost.py`), `tests/unit/pricing/`.

**Acceptance tests.**
- Cost equals input × input price + output × output price + cache read × its price + cache write × its price, per role, summed; computed by hand in the test with an injected table.
- A model missing from the table raises an error naming the model; it is never priced at zero.
- The table's date is exposed and travels with the result (`config_fingerprint` changes when the price date changes).
- Loading a table with a negative price or a missing date fails.
- Reasoning tokens are not billed twice when they are already inside output.

**Out of scope.** Fetching prices from a provider, currency conversion.

#### T33 — Run store: results, events, content refs (M)

**Goal.** Persist every trial's `RunResult`, its `Event` list and its content payloads, with secrets scrubbed before anything is written (SPEC §9.1, S2.6 item 2).

**Files.** `src/assay/runstore/` (`store.py`, `scrub.py`), `tests/unit/runstore/`.

**Acceptance tests.**
- `write_result` then `read_result` returns an equal `RunResult`; `write_events` then `read_events` returns the same events in `seq` order.
- Content payloads are stored by content hash and referenced by `content_ref`; the same payload stored twice yields one object.
- Scrubbing: a known credential value and common token patterns (AWS key id, GitHub token, PEM block) in a tool result are replaced before the write; the original value is absent from every file under the run directory.
- Events that are missing `seq` order or carry a payload inline in `data` beyond a size limit are rejected.
- Results are listed per task and per adapter, and per-run totals of tokens and cost are computed from stored results.
- A run directory is written atomically: an interrupted write leaves no half-written result that reads as valid.

**Out of scope.** Span-tree export, Langfuse and Phoenix export, ATIF export, replay HTML.

### Metrics, statistics, scorecard

#### T34 — Per-trial and per-task metrics (M)

**Goal.** Compute the correctness, time, token and cost metrics of SPEC §5 from stored results, reduced per task and reported per HUT and tier.

**Files.** `src/assay/metrics/` (`trial.py`, `reduce.py`), `tests/unit/metrics/`.

**Acceptance tests.**
- Pass rate counts only valid trials: `INFRA_ERROR`, `GRADER_ERROR` and `INVALID` leave both numerator and denominator; `TIMEOUT` and `BLOCKED` count as non-passes.
- Regression rate counts trials that broke a P2P test; crash-adjusted pass rate counts `HARNESS_CRASH` trials as failures while the plain pass rate reports them separately.
- Per-task reduction is the mean over that task's valid trials; a task with no valid trial yields NA, not 0, and is excluded from the task count.
- Each rate comes with its `n` (tasks, and trials), and a rate computed over zero tasks is NA.
- Working time is wall minus provider wait minus permission wait; a negative result is clamped and flagged.
- Tokens: input includes cache reads and writes; reasoning tokens are reported separately and as `unavailable` (never 0) when the adapter capability says `none`.
- Tool calls carry a "lower bound" marker when the adapter reports `tool_counts_verified: false`, and no marker otherwise.
- Medians over an even number of values are the mean of the two middle values (tested on a hand-computed case).
- Per-trial unreduced scores are returned beside the reductions, and tier breakdowns put an `unlabelled` task in its own group.
- Two HUTs' rows are computed over the intersection of tasks both ran, and the dropped tasks are listed.

**Out of scope.** Overthinking Index (T35), pass@k (T36), attempt-wise pass, scope discipline.

#### T35 — Overthinking Index (M)

**Goal.** Effort on its own axis, relative to passing runs on the same task, per the SPEC §5 definition.

**Files.** `src/assay/metrics/overthinking.py`, `tests/unit/metrics/test_overthinking.py`.

**Acceptance tests.**
- A task's baseline is the median effort of its passing runs across all HUTs and epochs in the supplied baseline set, separately for output tokens and working seconds.
- Fewer than 3 passing runs in the baseline set yields NA for that task; the value is never zero.
- `OI_tok` and `OI_sec` of a passing run are its effort divided by the baseline; a run with the baseline's exact effort has OI 1.0.
- Failing runs are never pooled into a HUT's OI; their effort goes to wasted effort = effort on failing runs / effort on all runs (hand-computed case).
- Per HUT and tier: median over tasks of the per-task median OI over that HUT's passing runs; tasks with NA baseline are skipped.
- Easy-task overspend flag: a passing easy-tier run with `OI_tok` or `OI_sec` above 2.0 is flagged; a run at exactly 2.0 is not.
- Overspend rate is the share of a HUT's passing easy runs flagged, with the run ids listed; no passing easy runs yields NA.
- The baseline set id is returned with the result, and two different baseline sets give different numbers for the same runs.
- OI is computed only on tasks both compared HUTs pass; tasks only one HUT passes are excluded and counted.

**Out of scope.** Frozen, versioned baseline storage beyond passing a set id; the three "does thinking buy accuracy" checks of SPEC §5.

#### T36 — pass@k and pass^k (L)

**Goal.** The two repeat-aware estimates of SPEC §5.

**Files.** `src/assay/metrics/repeats.py`, `tests/unit/metrics/test_repeats.py`.

**Acceptance tests.**
- With n = 5 trials and c = 1 pass, pass@3 is 0.6; with c = 3, pass@3 is 1.0 and pass^3 is 0.1 (both hand-computed from the formulas).
- pass^k is `C(c, k) / C(n, k)`: c below k gives 0; c = n gives 1.
- A task with n < k is excluded from both averages and counted.
- The default k equals the epoch count (3) and a different k is accepted.

**Out of scope.** Attempt-wise pass, human baseline.

#### T37 — Statistics: CIs, paired differences, MDE (H)

**Goal.** Confidence intervals, paired HUT–HUT comparison and the minimum detectable effect of SPEC §8.1–S8.2.

**Files.** `src/assay/stats/` (`ci.py`, `paired.py`, `power.py`), `tests/unit/stats/`.

**Acceptance tests.**
- A mean is reported with n and a 95% CI of mean ± 1.96 × SEM, where the SEM is over per-task trial means; pooled trials give a different (wrong) answer and the test pins the per-task one.
- Identical per-task scores give a zero-width interval; n = 1 yields NA.
- Paired difference over common tasks: difference of means, its standard error, its CI, and the correlation ρ of per-task scores between the two HUTs (checked on a hand-computed two-task case).
- Tasks present for only one HUT are excluded from the pair and counted.
- MDE = 2.80 × σ_d / √n with σ_d² = 2σ_b²(1 − ρ) + 2σ_w²/K and total variance 0.25: at n = 60, K = 3 the result is about 15 pp when all variance is within tasks, about 18 pp at ρ = 0.5 and about 26 pp at ρ = 0 (matching the SPEC table within rounding).
- Repeats shrink only the within-task term: raising K from 1 to 10 lowers the MDE in the all-within case and leaves it unchanged in the all-between case.
- MDE for a continuous metric (working time) uses that metric's observed variances.
- With zero observed events in n tasks the reported upper bound is 3/n (rule of three); n = 60 gives 5%.
- With fewer than 3 repositories, the clustered interval is reported as not identified and the task-level paired CI is returned with that caveat attached.
- Estimates are computed with a seeded resampler and are reproducible for a fixed seed.

**Out of scope.** Hierarchical bootstrap over repositories (returned as not identified at this scale), Krippendorff's alpha.

#### T38 — Decision rules (M)

**Goal.** Turn statistics into the calls of SPEC §8.4, with no composite score.

**Files.** `src/assay/stats/decisions.py`, `tests/unit/stats/test_decisions.py`.

**Acceptance tests.**
- Arms that differ in model resolved name, HUT version, resources, search setting or image digests are `unmatched`; no call is produced for them and the differing field is named.
- Tie: the paired CI includes 0, or |Δ| is below 3 pp. Each rule is tested alone and together.
- Difference: requires a CI excluding 0, |Δ| at least 3 pp and a report MDE below |Δ|. Each missing condition alone turns the call into `insufficient` (CI excludes 0 and |Δ| ≥ 3 pp but MDE above |Δ|) or `tie`.
- Exactly |Δ| = 3.0 pp satisfies the threshold.
- On a correctness tie the decision moves to the secondary axes in order (regressions, working time and cost, Overthinking Index) and reports which axis decided, or `no_favourite` when all tie.
- Self-reported numbers passed in as perception data never fill a scorecard row and are returned labelled as perception.
- A 10-task smoke run is always labelled as not for ranking.

**Out of scope.** UX rubric as a decision axis, noise-floor control arm (v2), pre-registration storage.

#### T39 — Scorecard and `assay report` (M)

**Goal.** Render the MVP rows of the SPEC §8.3 layout for one or two HUTs and restate the report's own MDE.

**Files.** `src/assay/report/` (`scorecard.py`, `render_text.py`, `render_json.py`), `src/assay/cli/report.py`, `tests/unit/report/`.

**Acceptance tests.**
- `assay report --run <id>` reads stored results and prints a table with one column per HUT and a paired-difference column; it exits 0 and writes nothing to the catalog.
- The header row shows, per HUT, the resolved model name and release date, HUT version, config fingerprint and search setting, and once: tasks n by tier, trials K, infra-error share and price-table date.
- Rows rendered: pass rate all and per tier with n and CI; crash-adjusted pass rate; regressions; pass@3 and pass^3; working time median per tier; wall time; provider wait as a share of wall; permission denials; output tokens median with reasoning tokens; cache read and write; cost per task median; tool calls and turns with the lower-bound marker when applicable; protocol retries; Overthinking Index tokens and seconds per tier; easy-task overspend rate; wasted effort; tamper flags.
- Every pass-rate cell shows its CI and n; an NA cell prints `NA` and never `0`.
- The paired column prints difference, CI and the call from T38; unmatched arms print `unmatched` and the reason instead of a call.
- The report prints the MDE line for its own task count and a caveat line when fewer than 3 repositories are present.
- The JSON form contains the same numbers as the text form (compared value by value), so the text is a view of the JSON.
- Rows outside the MVP (UX rubric, framing gap, cheat rate on impossible variants, eval awareness) are omitted and listed once as "not measured in this report"; there is no composite score field anywhere in the JSON.
- Per-run lines give the path to the result, diff and trace for each trial.

**Out of scope.** Replay links, HTML output, perception rows.

#### T40 — End-to-end smoke: collect, run, scorecard (M)

**Goal.** One test that drives the whole MVP on a tiny fixture repository with no docker and no network: collect, run two fake HUTs, report.

**Files.** `tests/e2e/conftest.py` (builds the fixture repository with real `git`), `tests/e2e/test_smoke.py`, `tests/fixtures/e2e/`. Fixes for defects found on the way land in the owning module.

**Acceptance tests.**
- The fixture repository has a base commit with a failing-to-write feature and several merged branches, each fixing one bug and adding one test, plus distractor merges: a closed-but-unmerged branch, a change with no test and a test whose outcome depends on the wall clock.
- `assay collect` with a config whose source reads that repository and whose test runner executes `python -m pytest --json-report` locally produces a catalog with one admitted record per genuine merge and rejected records with the expected `rejection_code` for the distractors.
- `assay run` with two scripted adapters (one applies the gold patch, one applies nothing), 3 epochs each, over the admitted tasks writes 2 × 3 × tasks results, and every trial is graded by the real grader running pytest on a local sandbox.
- `assay report` on that run shows a pass rate of 100% with a zero-width CI for the gold-patch HUT, 0% for the no-op HUT, and the call `better` with an MDE line.
- A third scripted adapter that edits a test file to make it pass yields `INVALID` results with the file in `protected_paths_touched`, and the report shows the tamper flag.
- Running `assay collect` a second time adds no records.
- No step in the test requires docker, the network or a harness CLI.

**Out of scope.** Anything new: this task adds no features.

## 4. Merge and commit order

**Batches.** Each batch is a stack of small PRs on top of the previous batch. A PR is one task, or two or three tightly coupled tasks when their tests only make sense together (T17 and T18, T36 with T34's tail).

| Batch | Tasks | Notes |
|---|---|---|
| 1. Foundation | T01 → T02 → (T03 ‖ T04) | Strictly first. T03 and T04 are independent; merge T03 first if both are ready, because T05 follows it. |
| 2. Collector I/O | (T05 → T07) ‖ T06, then T08 → (T09 ‖ T10) | T06 needs only T02 and can start inside batch 1 once T02 merges. |
| 3. Collector core | T11, T12 → T13, T14, T15, T16 ‖ T19, T20 | Five independent lines after T11 and T12. |
| 4. Validation and admission | T17 → T18 → T21 → T22 → (T23 ‖ T24) | T21 is the join point for batch 3. |
| 5. Adapters | T25 → (T26 → T27) ‖ T30 ‖ T32 ‖ T33 | Starts as soon as T02 and T04 merge; does not wait for the collector. |
| 6. Runner | T28 → T29 → T31 | T28 needs T15's docker wrapper and T25's `PreparedRun`. |
| 7. Reporting | T34 → (T35 ‖ T36 ‖ T37 → T38) → T39 | T34 needs T29, T32, T33. |
| 8. Smoke | T40 | Last. |

**Commits.** Work on a branch per task, named `stack/<batch>-<task-id>`. Inside a task, commit in TDD order where practical: `test(Txx): …` for the failing acceptance tests, `feat(Txx): …` for the implementation, `refactor(Txx): …` for cleanup, or one squash commit per task when the intermediate states do not build. A commit that adds a failing test is followed immediately by its implementation commit in the same PR.

**Review checklist for every PR.**
- Every acceptance test in the task's section exists and is named after the behavior it checks.
- Each new test was seen failing; the PR description says what the failure was.
- No test reads source files or config files to assert on their text.
- Any test needing docker, the network or a harness CLI carries the `integration` marker.
- The diff is under about 600 lines including tests; if not, the task is split before review.
- A spec gap found while implementing is written into the PR description and resolved in SPEC.md or COLLECTOR.md in a separate `docs:` commit, not patched over in code.

## 5. Deferred (v2 and later)

Listed so that tasks do not grow into them. All are in scope for v2 or v3 in SPEC §11 or COLLECTOR §14.

**Collecting.**
- Source providers: GitLab, Bitbucket Cloud and Data Center, `git_http`; GitHub App authentication (`auth.method: app`).
- Trackers: GitLab issues, Linear, Jira Data Center; `vault` and `file` secret kinds; Postgres and object-store catalog backends.
- Automatic leak detectors beyond the mechanical rules (COLLECTOR §7 rows 7 and 10, including the LLM-judge gate); `split_ambiguous` detection beyond the heuristic.
- Repo-level shared images with checkout reuse across many commits, package mirrors, image-cache eviction, `assay env suggest`, multi-language log parsers.
- Fork families, `purge` removal policy, `assay catalog revalidate`, monthly named snapshots, GH Archive discovery, cron schedule matching, `--recheck`.
- Multi-reviewer ensembling, measured human time, empirical and calibration difficulty, gate G4 at intake.

**Running and grading.**
- The model proxy with token and cost ground truth per role. **Note for review:** SPEC §11 lists the proxy as an MVP deliverable. This plan takes tokens and cost from each HUT's own usage report and marks tool counts as lower bounds, which is weaker (S3.3). Move a proxy task into batch 6 if the MVP must have proxy-sourced numbers.
- Sandbox pool and pre-warming; revert-and-regrade for every run; fuzzed holdout tests; hack monitors and their adjudication; exploit-agent runs.
- Adapters other than Claude Code and Codex CLI (Aider, OpenCode, IDE and hosted HUTs, recorded sessions); OpenTelemetry channel; reasoning-effort and thinking A/B reporting.
- Same-HUT control arm (noise floor), contamination stratification, cost caps, nightly canary runs and drift alerts.

**Reporting.**
- Paired-framing variants, impossible variants and the flag-for-human path, stop and blocker rates, eval-awareness rate, cheat rate.
- Human review rubric and rater agreement (Krippendorff's alpha), blinding, the LLM judge as assistant.
- Trace export: Langfuse, Phoenix, ATIF; vibe-replay integration and one replay HTML per run; the annotation overlay.
- Hierarchical bootstrap CIs over repositories, re-tiering on observed difficulty, the success-versus-human-time curve, cost dashboards.

