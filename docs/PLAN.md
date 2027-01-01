# Assay MVP: implementation plan

This plan turns [SPEC.md](SPEC.md) and [COLLECTOR.md](COLLECTOR.md) into reviewable tasks for the MVP phase only (SPEC §11, COLLECTOR §14). Section references such as `C5.6` point at COLLECTOR.md §5.6 and `S8.4` at SPEC.md §8.4.

The foundation (T01–T04), leftover fixes (F1–F5, D1–D2), and collector (C1–C13, E1–E10) are on `main`; E11 (Jira Cloud tracker) is built on its branch and in review (see its Shipped note). The eval harness replaces the unstarted T25–T40 tasks with EV0–EV21, implemented Docker-first (EV0–EV17) followed by the second sandbox backend on OpenShell (EV18–EV21). EV0–EV12 are on `main`; EV13–EV21 are written and in review as one stack, PRs #70–#119.

## 1. Conventions

- **Stack.** Python 3.11+ (CI covers 3.11 and 3.12), managed with `uv`. Package `assay` lives in `src/assay/`. Layout on main, which every later task follows:
  - `src/assay/types.py` for SPEC types and enums
  - `src/assay/serde.py` (`to_json_dict` / `from_json_dict`)
  - `src/assay/catalog/records.py` for catalog record types, including `Watermark` (import it from there, never redefine it)
  - `src/assay/catalog/errors.py` for catalog exceptions (re-exported from `assay.catalog.store`)
  - `src/assay/eval/` for the eval harness (`run_*` functions registered in `cli.py`)
  - flat `tests/test_<area>.py` (not `tests/unit/…` or `tests/integration/…`)
- **Typing.** `mypy --strict` covers both `src` and `tests` (`[tool.mypy] strict = true`, `files = ["src", "tests"]`).
- **CLI.** The entry point is `src/assay/cli.py` (455 lines on main). Subcommand logic lives in feature packages (`collect/`, `review/`, `catalog/`, `eval/`) as `run_*` functions registered in `cli.py`; there is no `src/assay/cli/` package.
- **ABCs.** A subclass missing an abstract method fails at *instantiation* (`TypeError`), not at class creation.
- **Method.** Strict TDD for every task: write the acceptance tests first, watch them fail for the right reason (a failing *assertion*, not an `ImportError`), write the smallest implementation that passes, then refactor. Land a stub first so the new test can fail on its `assert`. A task is done when its tests pass and the previous tasks' tests still pass.
- **Non-tautological tests.** Tests exercise behavior through public functions and the CLI: give input, assert the output or the visible side effect (or the call log of an injected fake). They never assert on source text, on the contents of `pyproject.toml` or workflow files, or on constants by reading them back from the module under test. Never weaken a test.
- **External systems are faked.** GitHub, Jira, docker, OpenShell and the harness CLIs are reached only through small interfaces, and unit tests inject fakes. Git itself runs for real in tests on temporary repositories, because it is local and deterministic.
- **Integration tests are opt-in.** Anything that needs docker, the network or a real harness CLI lives flat under `tests/` (for example `tests/test_docker_integration.py`) with `@pytest.mark.integration`; a test that needs a live OpenShell carries `@pytest.mark.openshell`. Both markers are registered in `pyproject.toml` and deselected by default in `pytest`, and every such test has a unit-level twin using a fake so CI checks the behavior. The OpenShell spike (EV18) added the first tests to carry it.
- **Size.** Each task is one reviewable commit series of roughly under 600 lines including tests. A task that outgrows that is split before it is started, not after. (T02 shipped at about 2.1k lines in PR #6; that size was accepted once and is not a precedent.)
- **Plan changes** go through a docs PR. No code PR edits `docs/` (except the single doc file a task explicitly names: `docs/DOCKER-EGRESS.md` in EV14c and `docs/OPENSHELL.md` in EV18).

## 2. Task table

Complexity: L under a day, M one to three days, H three to five days. "Depends" lists tasks whose interfaces must be merged first.

### Foundation (done on main; PRs #4, #6, #7, #8, #9, plus F1–F4 and D1 as #10–#14)

| ID | Title | Cx | Depends | Spec refs |
|---|---|---|---|---|
| T01 | Repo skeleton, CLI entry point, CI | L | — | — |
| T02 | Core types with validation and JSON round-trip | M | T01 | S3.1, C8, C6 |
| T03 | Config schema and loader | M | T02 | C9, C3 (auth), C5.1 |
| T04 | File-backed catalog store | M | T02 | C2 (storage), C8, C5.9 |

### Batch 2 leftovers (done on main; PRs #15, #16)

| ID | Title | Cx | Depends | Spec refs |
|---|---|---|---|---|
| F5 | Blob repair, directory fsync, umask mode | L | — | C2 (storage) |
| D2 | Re-plan batch 2 in PLAN.md and amend COLLECTOR | M | — | this document |

### Collector, first useful slice (C1–C13; done on main through PR #35)

| ID | Title | Cx | Depends | Spec refs |
|---|---|---|---|---|
| C1 | Source-provider types, ABC and in-memory fake | M | D2 | C3 |
| C2 | HTTP transport: retries, rate-limit wait, no secret in errors | M | C1 | C3 |
| C3 | GitHub adapter: listing, pull and files | M | C1, C2 | C3 |
| C4 | GitHub adapter: commits, merge base, file, clone URL | M | C3 | C3 |
| C5 | Metadata gate, listing window and skip set | M | C1 | C5.1, C5.8 |
| C6 | Diff split into a gold patch and a test patch | L | D2 | C5.3 |
| C7 | Git operations on real temporary repositories | M | D2 | C5.2 |
| C8 | `pytest_json` parser, A/B/C validation and flake repeats | M | D2 | C5.5, C5.6 |
| C9 | Catalog: decisions table, catalog meta, upsert fix, `candidate→admitted` | M | D2 | C8, C5.8, C5.9 |
| C10 | Record assembly: statement, content hash, size, structural check, admission | M | C6, C8, C9 | C5.7, C6, C7, C12 |
| C11 | `collect_source` pipeline with lease and watermark | M | C4, C5, C7, C10 | C5.8, C10 |
| C12 | Docker `TestRunner` for a prebuilt image | M | C8 | C5.4 |
| C13 | `assay collect` CLI, exit codes, and auto-mode config validation | M | C11, C12 | C9, C10, C12 |

Recommended linear order for one implementer: `D2 → C1 → C2 → C3 → C4 → C5 → C6 → C7 → C8 → C9 → C10 → C11 → C12 → C13`. After D2 merges, a second implementer can run C6→C7, C8 and C9 in parallel off D2, merge-forward before C10. C10's base is the merge of C6, C7, C8 and C9 (in the linear stack that is C9, after C6–C8 have been merged into it). C13 does not depend on F5; F4 is already on main.

### Collector, after the slice (E1–E10 done on main through PR #48; E11 in review)

| ID | Title | Cx | Depends | Spec refs |
|---|---|---|---|---|
| E1 | Tracker interface, `github_issues`, linking, `allow_pull_statement` | M | C13 | C4, C5.1, C7 |
| E2 | Dockerfile environment and static lint | M | C12 | C5.4 |
| E3 | Private sources: git credential helper, token auth to API | M | C13 | C3 (auth) |
| E4 | Run journal, `assay collect status` / `resume` | M | C13 | C5.8, C10 |
| E5 | Binary gold file fetched at `head_sha` | L | C10 | C5.3, C7 (binary) |
| E6 | Shallow-history snapshot | L | C7 | C5.2 |
| E7 | `flake_policy: test` | L | C8, E8 | C5.6 |
| E8 | Sign-off queue and `verification_tier` | M | C13 | C12 |
| E9 | `assay catalog list/show/retire` | M | C13 | C10, C11 |
| E10 | `assay source add/remove` with `keep` / `retire` | M | E9 | C10, C11 |
| E11 | Jira Cloud tracker (in review) | M | E1 | C4, C7 |

Linear base after C13: `E1 → E2 → E3 → E4 → E5 → E6 → E8 → E7 → E9 → E10`, with E11 stacking on E1 (and merging forward onto E10). E5 needs only C10; E6 needs only C7; E8 needs only C13 and stacks on E6 in the linear line; E7 stacks on E8 because it routes pruned records to the sign-off queue (it does not need E6); E2 needs C12. Those can start earlier and merge forward.

### Eval harness (EV0–EV12 on main; EV13–EV21 written and in review as #70–#119; supersedes T25–T40)

Two interchangeable sandbox backends sit behind one six-operation `SandboxBackend` interface (`src/assay/eval/sandbox/`): plain **Docker** is the default and is built first (EV0–EV17); **OpenShell** is the second backend (EV18–EV21), built after EV17 and gated on the EV18 spike, which the plan placed on the Linux trial host. Grading is outside `SandboxBackend` and always uses `DockerTestRunner` with `--network none` and `harden=True`. The minimal credential-injecting model gateway (EV14a–EV14c) is in the MVP. Runs use a subscription token with trial, wall-time and token caps (no dollar cost or price tables). Epochs are 0-based (`epoch >= 0`), and image references use the catalog's bare `sha256:<64 hex>` digest.

| ID | Risk | Title | Depends |
|---|---|---|---|
| EV0 | L | Docs: reconcile PLAN and SPEC with the eval design | — |
| EV1 | M | Eval types and config loader (credentials, budget, backend) | EV0 |
| EV2 | M | Migrations 0008–0009 and `EvalStore` | EV1 |
| EV3 | M | Task selection and `EvalTask` loader | EV1, EV2 |
| EV4 | M | Base-tree builder and cache (history hidden, E3 creds) | EV3 |
| EV5 | M | Adapter interface, registry, generic CLI adapter, fake adapter | EV1 |
| EV6a | M | `SandboxBackend` interface, `FakeBackend`, backend contract test, bundle digest | EV5 |
| EV6b | M | Docker backend: argv, mounts, env allowlist, limits | EV6a |
| EV6c | M | Docker backend: streaming runner, timeout, cleanup, Docker integration test | EV6b |
| EV7 | M | Patch extraction and vetting | EV4 |
| EV8 | H | Grader (fresh Docker container, test reset, integrity checks) | EV7, EV3 |
| EV9 | H | Trial lifecycle (`run_trial`) | EV2, EV4, EV5, EV6c, EV7, EV8 |
| EV10a | M | `assay eval run` core: plan, shuffle, resume, trial and wall-time caps (serial) | EV9 |
| EV10b | M | Parallel workers, `eval tasks`, `eval status`, CLI registration | EV10a |
| EV11a | M | Statistics core: per-task scores, Wilson, cluster bootstrap | EV1 |
| EV11b | M | Paired-test functions: exact McNemar, paired bootstrap, sign-flip, Holm, power, MDE | EV11a |
| EV12 | M | `assay eval report` (first usable result) | EV10b, EV11a |
| EV13 | M | `assay eval compare`: matching, verdict table, report text | EV11b, EV12 |
| EV14a | H | Gateway: setup-token credential injection, filters, usage metering, token budget | EV1 |
| EV14b | M | Docker backend egress: internal network, bridge-bound gateway, credential placeholders | EV6c, EV10b, EV14a |
| EV14c | M | Integration tests: reachability, firewall rule, public IP/DNS blocked, real-harness check | EV14b |
| EV15 | M | Session replay | EV9, EV14b |
| EV16 | M | Budgets: token caps, provider-limit stop, token and time reporting | EV10b, EV14a |
| EV17 | M | End-to-end smoke test and README section | EV0–EV16 |
| EV18 | M | OpenShell spike: prove sandbox, placeholder credential, denied egress on the mini PC | EV6a |
| EV19 | H | `OpenShellBackend` (CLI-driven, fake-CLI tests) | EV6a, EV9, EV18 |
| EV20 | M | OpenShell strict policy generator, boundary policy, prover CI job | EV19 |
| EV21 | M | OpenShell wiring, concurrency limit, denial reporting, backend-equivalence test | EV20, EV12 |

**As built (5 December 2026).** Four things differ from the table above, each measured and each written up where the code's docs point:

- **The gateway is a container.** EV14b and EV14c were written with the gateway in the harness's process, on the trial network's bridge address. That address can be bound only where the Docker daemon is the host's own; on OrbStack, whose daemon runs in a virtual machine, no credentialed trial could run. The gateway now runs in a stock Python image, in a container on the trial's network (`sandbox.gateway_image`), and the host rule is one static line (`docs/DOCKER-EGRESS.md`). Approved by Sheldon on 4 December as "option B". It was built as PRs #94–#100 and #102–#103, and the integration tests were rewritten for any Docker host in #119.
- **The spike ran on the Mac, not on the mini PC.** EV18's gate was placed on the Linux trial host; OpenShell was installed on the Mac on 4 December and Sheldon asked that evening for the spike to run there and for EV19–EV21 to go ahead. Six items pass there (`docs/OPENSHELL.md`). EV19–EV21 are built on that. A run on the backend refuses to start unless that document records the gate's passes, so **the mini PC still owes the spike a run**: until it has one, a run there reads the Mac's.
- **The strict policy's inputs and harness are writable** on OpenShell, where the Docker backend mounts them read-only: a sandbox has no mounts, and OpenShell refuses an upload into a read-only path. Everything else the policy says is proved within its boundary by `openshell-prover` in CI. What else differs between the backends is in SPEC section 13.
- **Large tasks were split.** EV14b's gateway as a container is #94–#100 and #102–#103, EV18 is #90–#93 and #101, EV19 is #104–#112, EV20 is #113–#114 and EV21 is #115–#118; each PR is under about 600 changed lines, as section 1 asks.

#### Superseded T25–T40 mapping

| Old ID | Replaced by | Notes |
|---|---|---|
| T25 | EV5 | Pure `invocation` / `report` `HarnessAdapter` (no `prepare/run/collect/teardown`); `AdapterCapabilities` in `SPEC.md` §3.1 and `types.py` has 12 fields, not 13 |
| T26, T27 | EV5 + config | Generic `cli` adapter with harness bundles (`/opt/harness`); Claude Code / Codex are config entries (or thin `report` subclasses) |
| T28 | EV6a–EV6c, EV14a–EV14c, EV18–EV21 | Mostly new work (not a reuse of `DockerTestRunner`): `SandboxBackend` for Docker (default) + OpenShell (second), plus the credential-injecting model gateway in MVP |
| T29 | EV9, EV10a, EV10b, EV16 | 0-based epochs (`epoch >= 0`); `src/assay/eval/` `run_*` functions registered in `cli.py`; trial, wall-time and token caps + provider-limit stop |
| T30 | EV3, EV4 | `EvalTask` loader using bare `sha256:` image digests (never loads `gold_patch_ref`), plus host-side `TreeCache` (`trees.history: none \| shallow`); note `COLLECTOR.md` still spells `name@sha256:...` (open doc drift outside EV0) |
| T31 | EV7, EV8 | Host-side diff extraction (`patch.py`) + fresh-container Docker grader (`DockerTestRunner(..., harden=True)`, test reset, protected globs, multi-report/exit-status checks) |
| T32 | Dropped (D4) | Subscription tokens have no per-token price; no price tables or dollar cost accounting |
| T33 | EV2, EV15 | `eval_runs`, `eval_arms`, `eval_trials`, `eval_artifacts` migrations (`0008`–`0009`) in the catalog SQLite + blobs, plus scrubbed optional replay |
| T34, T36 | EV11a, EV12 | Per-task scores (`pass@1`), Wilson and cluster bootstrap CIs, crash-adjusted rate, per-tier split |
| T35 | Deferred | Overthinking Index is deferred outside the eval MVP |
| T37 | EV11b | Exact McNemar, paired bootstrap, sign-flip permutation, Holm adjustment, power and MDE |
| T38 | EV13 | Verdict table (`unmatched`, `tie`, `better`, `better_but_underpowered`) |
| T39 | EV12, EV13 | `assay eval report` and `assay eval compare` |
| T40 | EV17 | End-to-end smoke test (no Docker, no network) and README section |

## 3. Tasks

### Foundation

#### T01 — Repo skeleton, CLI entry point, CI (L)

**Status.** Done. PR #4, with CI later covering 3.11 and 3.12, `mypy --strict` on `src`, and `assay --help`.

**Goal.** A working package that installs with `uv`, prints its version and runs lint and tests in CI on Python 3.11 and 3.12.

**Files.** `pyproject.toml` (hatchling or `uv_build`, `uv.lock`, pytest, ruff and mypy configuration, `integration` marker), `.github/workflows/ci.yml`, `src/assay/__init__.py` (`__version__`), `src/assay/cli.py`, `tests/test_cli.py`.

**Acceptance tests.**
- `assay --version` (invoked through the console entry point) prints one line that equals the package's importable version and exits 0.
- `assay --help` exits 0 and lists the top-level command groups; `assay` with no arguments exits non-zero and prints usage.
- An unknown subcommand exits with a usage error and names the unknown word.

The `--help` test on main currently asserts only that the usage line contains `usage: assay`, because no subcommands have shipped. C13 tightens it so `collect` is listed.

**Out of scope.** Any real command. The workflow file and `pyproject.toml` are reviewed by eye; no test reads them.

#### T02 — Core types with validation and JSON round-trip (M)

**Status.** Done. PR #6. `Tier.UNLABELLED` shipped; the earlier "confirm before T02" note is closed.

**Goal.** The dataclasses and enums of SPEC §3.1 and the task record types of COLLECTOR §8, with validation at construction and a stable JSON form.

**Files.** `src/assay/types.py`, `src/assay/serde.py` (`to_json_dict` / `from_json_dict`), `src/assay/catalog/records.py` (record types including `Watermark`), `src/assay/_validation.py`, `tests/test_types.py`, `tests/test_serde.py`, `tests/test_catalog_records.py`.

**Acceptance tests.**
- Every SPEC §3.1 type and every COLLECTOR §8 record type can be built with valid values and round-trips through `to_json_dict`/`from_json_dict` with equality, including nested tuples, mappings, `UUID`, `datetime` and `date`.
- JSON datetimes carry a timezone: a naive `datetime` is rejected with a message naming the field; a round-tripped value keeps the instant.
- Enum values that are not members (for example `Outcome("win")`) raise, and the serialized form uses the member's string value, not its Python name.
- Validation rejects: negative counts or seconds; `f2p_passed > f2p_total`; an empty `task_id`; an `image` without a digest; `AdmissionStatus.REJECTED` without a `rejection_code`; `valid_reward=False` on `Outcome.PASSED`.
- `task_id` has the `{provider}:{owner}/{repo}:{pull_number}` shape and a malformed one is rejected.
- Unknown keys in incoming JSON are rejected rather than dropped, so an older reader cannot silently mis-read a newer record.

**Out of scope.** Behavior beyond validation and serialization. `SourceProvider` and `IssueTracker` dataclasses (C1, E1), `SecretRef` (T03), `Difficulty` fields beyond what COLLECTOR §6 stores.

#### T03 — Config schema and loader (M)

**Status.** Done. PR #7, with F2 (#11), F3 (#12) and F1 (#13, CRLF with no final newline) follow-ups on main.

**Goal.** Load and validate the COLLECTOR §9 YAML into typed objects, with precise errors, a `config_hash`, and secrets that exist only in memory.

**Files.** `src/assay/config/` (`schema.py`, `loader.py`, `secrets.py`, `duration.py`, `edit.py`, `errors.py`, `redact.py`), `tests/test_config.py`.

**Acceptance tests.**
- The full COLLECTOR §9 example (both sources) loads; defaults are applied (`watermark_overlap` 7 days, `flake_runs` 3, `flake_policy: instance`, `review.reviewers: 1`, `retention.on_remove: keep`); durations such as `15m`, `7d`, `180d` and `2h` parse to timedeltas and an unparseable duration is an error.
- A missing required key (`id`, `provider`, `repo`, `visibility`, `tenant`, `default_branch`, `issue_tracker`, `environment`) fails with a path such as `sources[1].environment.test_cmd`, and all errors are reported in one list rather than the first only.
- Cross-field rules fail with a path: unknown `provider` or tracker `type`; `auth.method: none` with `visibility: private`; `environment` with neither `dockerfile` nor `image`; `environment` with both; an invalid regex in `pull_links` or `link_patterns`; `collector_version` above the running build.
- Any `auth` key outside the reference fields of COLLECTOR §3 (for example `token: ghp_x`) is rejected with a path and the message does not echo the value.
- `config_hash` is the SHA-256 of canonical JSON: it is stable across key reordering, whitespace and comments; it changes when any effective value changes; and it hashes secret reference names, so pointing a token at a different environment variable changes the hash while the value is never read.
- `effective_source_config` merges a source with the defaults it inherits, and the hash of one source does not change when an unrelated source is edited.
- `resolve_secret` reads only from the environment; an unset name raises an error that names the variable and the config path but not a value; `file` and `vault` kinds are rejected as unsupported in the MVP.
- `repr` and the exception message of a loaded config and of a resolved credential never contain a secret value, even when the environment variable's value is set to a distinctive string.
- `add_source` appends an entry and rejects a duplicate `id`; `remove_source` deletes by `id` and preserves the formatting and comments of the rest of the file; both refuse to write a file that would not load.

**Out of scope.** The `assay source add/remove` commands (E10), Postgres or object-store catalog URIs, schedule matching, `vault` secrets. Loader checks that reject illegal `review.mode: auto` combinations land in C13.

#### T04 — File-backed catalog store (M)

**Status.** Done. Shipped as PR #8 (blobs) and PR #9 (SQLite), with F4 (#14) follow-ups on main. Errors live in `src/assay/catalog/errors.py` and are re-exported from `store`. Do not recreate `errors.py`.

**Goal.** A `file://` catalog: a SQLite database for metadata and a directory tree of content-addressed blobs.

**Files.** `src/assay/catalog/` (`store.py`, `blobs.py`, `records.py`, `errors.py`, `migrations/0001_initial.sql`, `migrations/0002_watermark_stamp.sql`, `migrations/__init__.py`), `tests/test_catalog_blobs.py`, `tests/test_catalog_store.py`.

**Acceptance tests.**
- `put_blob` stores content under `sha256:<digest>` and returns the ref; `get_blob` returns the same bytes; the same content stored twice yields one file; two different contents yield two refs.
- A blob whose bytes no longer hash to its ref is reported as corrupt instead of being returned.
- `upsert_record` inserts a new `task_id` and updates an existing one; a second identical upsert changes nothing (`updated_at` is unchanged); records with the same `task_id` from two sources are one row (unique constraint).
- Status transitions that shipped: `candidate → pending_review`, `candidate → rejected`, `pending_review → admitted`, `pending_review → rejected`, `admitted → retired`, `admitted → orphaned`, `orphaned → admitted`. Other pairs are rejected with the current and requested status named. (`candidate → admitted` is added in C9 for auto-admit.)
- Watermarks are stored and read per `source_id`; a source with no watermark reads as `None`. `set_status` and `set_watermark` take required keyword-only `Stamp` values (`collector_version`, `config_hash`). `get_watermark_stamp` returns the stamp last written with the watermark.
- Opening a catalog raises `CatalogBusy`, `CatalogCorrupt`, `CatalogSchemaTooNew` or `CatalogSchemaGap` (a `CatalogError` subclass) as appropriate; a read-only directory fails with `catalog_unwritable`.
- `task_ids_for_source` returns admitted, rejected and retired ids. (C9 adds `known_task_ids`, which includes every record status and decision rows.)
- `find_by_content_hash` returns the older record for a hash already stored, whichever source it came from. Later tasks use this; they do not rebuild it. A content-hash duplicate is recorded as a decision in C10, not as a second record.
- `acquire_lease` / `release_lease` are the run-lease API; C11 uses them rather than inventing another lease.
- Two processes opening the same catalog: the run lease is granted to one; the second either waits and acquires it after the first releases or after its time-to-live expires, or returns `unavailable` without waiting.

**Out of scope.** `postgres://` and object-store backends, tenant-scoped ACL filtering, purge of blobs (E10 handles removal policy at the catalog level). Blob `put()` repair, directory fsync and umask mode are F5.

Follow-ups already on main: D1 (#10, task-id case in COLLECTOR §5.9), F2 (#11, overlong duration), F3 (#12, read-only config dir), F1 (#13, CRLF with no final newline), F4 (#14, `CatalogSchemaTooNew` / `CatalogSchemaGap`).

### Batch 2 leftovers

#### F5 — Blob store repairs a corrupt blob, fsyncs the directory, and respects the umask (L)

**Status.** Done on `main` (PR #16).

**Goal.** `BlobStore.put` currently returns early when the path exists, so a corrupt blob can never be repaired. After `os.replace` the directory is not fsynced, so a rename can be lost in a crash. `mkstemp` leaves mode 0600. Fix: if the path exists, hash it; if it matches, return the ref without rewriting (mtime/inode unchanged); if it is corrupt, overwrite atomically with the new bytes. Fsync the file, then the shard directory, and the store root when the shard directory was just created. Set the blob file's mode to `0o666 & ~umask` (typically 0644). Private-repo isolation is the catalog directory's permissions.

**Files.** `src/assay/catalog/blobs.py`, `tests/test_catalog_blobs.py`.

**Acceptance tests.**
- Overwrite a blob's file with other bytes, `put(same data)`, then `get(ref)` returns the original bytes.
- An existing *good* blob is not rewritten (mtime and inode unchanged).
- A spy on `os.fsync` sees the shard directory's fd fsynced after the rename, and the root's fd too when the shard directory was just created (checked with `stat.S_ISDIR(os.fstat(fd).st_mode)`).
- With umask 0o022, a newly written blob file is mode 0o644. A repaired blob ends at the same mode. The test sets and restores the umask.

**Deps.** none. **Base.** main. **May run in parallel with D2.**

**Out of scope.** Blob GC and purge, checking every existing blob on open, changing the catalog directory's mode. No docs.

#### D2 — Docs: re-plan batch 2 in PLAN.md and amend COLLECTOR (M)

**Status.** Done on `main` (PR #15).

**Goal.** Make the specs match main and the locked decisions before any collector code. Docs only.

**Files.** `docs/PLAN.md`, `docs/COLLECTOR.md`.

**Deps.** none. **Base.** main. Every C-task stacks on it. May run in parallel with F5.

**Out of scope.** Code, and rewriting D1's Identity sentence in COLLECTOR §5.9 (already merged). No collector code starts before this PR merges.

### Collector, first useful slice

**Status (C1–C13).** All done on `main` (merged through PR #35).

Later collector tasks consume T04 APIs; they do not rebuild them. C11 uses `acquire_lease` / `release_lease`. C9 adds `known_task_ids` beside `task_ids_for_source`. C10 uses `find_by_content_hash` and writes a decision for a duplicate, not a second record. Records and decisions stamp `collector_version` as `assay.__version__`.

#### C1 — Source-provider types, ABC and in-memory fake (M)

**Goal.** `src/assay/sources/base.py` with `Commit`, `PatchFile`, `PullRequest` (including `base_sha`, `head_sha`, `merge_commit_sha: str | None`), `MergeBase` and `SourceProvider`. `src/assay/testing/fake_source.py` is a builder-seeded fake with a call log. `list_merged_pulls(self, since: datetime | None)`.

**Files.** `src/assay/sources/base.py`, `src/assay/testing/fake_source.py`, `tests/test_sources.py`.

**Acceptance tests.**
- `PullRequest(is_merged=True, merged_at=None)`, `is_merged=False` with a `merged_at`, and a naive datetime are each rejected with the field named.
- `PatchFile` rejects a `status` outside added|modified|removed|renamed, and `is_binary=True` with a non-None `diff`.
- Instantiating a subclass that lacks `list_merged_pulls` raises `TypeError` (at instantiation).
- The fake's `list_merged_pulls(since)` yields only merged pulls with `merged_at ≥ since`, ascending by (`merged_at`, `number`). `since=None` yields everything merged.
- Laziness: with a page size of 2 and 5 pulls, taking `next()` once logs one page fetch.

**Deps.** D2. **Base.** D2.

**Out of scope.** `rate_limit()` / `RateLimitStatus`, `clone_url` credentials, any real host.

#### C2 — HTTP transport: retries, rate-limit wait, no secret in errors (M)

**Goal.** `src/assay/transport/http.py`. A `Backend` protocol (request → status, headers, body), with clock, sleep and RNG injected. Exponential backoff with full jitter; base and cap are module constants (1 s and 60 s). A limiter keyed by (host, credential reference name).

**Files.** `src/assay/transport/http.py`, `tests/test_transport.py`.

**Acceptance tests.** Scripted fake backend.
- Network errors, 429 and 5xx are retried up to `retry.max_attempts`. With a fixed RNG, the recorded sleeps are exactly `rng × min(cap, base·2^n)`, never negative and never above the cap.
- A 404 or 401 is not retried: one call.
- After exactly `max_attempts` failures the client raises an error whose `str` and `repr` contain method, host and path but not the bearer token (a distinctive value).
- `X-RateLimit-Remaining` below `rate_limit.reserve` → the client sleeps until `X-RateLimit-Reset`. A wait longer than `max_wait` raises `RateLimitAbandoned` without sleeping.
- Two clients that share (host, token name) share one budget. A different token name gets its own budget.
- Missing quota headers are treated as unknown: no sleep and no "unlimited" assumption (the next 429 is still retried).
- Link-header pagination: `paginate()` follows `rel="next"` lazily.

**Deps.** C1 (stacking only; no code dependency). **Base.** C1.

**Out of scope.** The git credential helper (E3), GitHub App auth, and a real HTTP library beyond `urllib`.

#### C3 — GitHub adapter: listing, pull and files (M)

**Goal.** `src/assay/sources/github.py`, covering `list_merged_pulls`, `get_pull` and `get_diff` through C2. Listing follows COLLECTOR §3: `state=closed&sort=updated&direction=desc`, stop once a page's last `updated_at` is before `since`, keep merged pulls with `merged_at ≥ since`, yield ascending by (`merged_at`, `number`).

**Files.** `src/assay/sources/github.py`, `tests/test_sources_github.py`, `tests/fixtures/github/` (recorded JSON responses).

**Acceptance tests.**
- Listing over 3 pages (`sort=updated` desc) stops requesting once a page's last `updated_at` < `since`. The call log shows no 4th page.
- Closed-but-unmerged pulls (`merged_at: null`) are not yielded. The output is ascending by (`merged_at`, `number`), including two pulls merged in the same second.
- `get_diff` maps `files` to `PatchFile`: the four statuses, `previous_filename` for renames, and a missing `patch` → `is_binary=True, diff=None`.
- A missing required field (`merged_at` key absent) raises an error naming the endpoint and the pull number.
- `host` defaults to `api.github.com`. `host: github.example.com` uses `https://github.example.com/api/v3`.

**Deps.** C1, C2. **Base.** C2.

**Out of scope.** GraphQL, review comments, files beyond the API's 3000-file cap (record the cap as a rejection in C11 if it's hit).

#### C4 — GitHub adapter: commits, merge base, file, clone URL (M)

**Goal.** `get_commits`, `resolve_merge_base`, `get_file` and `clone_url` on the C3 adapter.

**Files.** `src/assay/sources/github.py`, `tests/test_sources_github.py`, `tests/fixtures/github/`.

**Acceptance tests.**
- `get_commits` returns the commits in order, with parents and aware `author_at`.
- `resolve_merge_base`: a squash merge (merge commit with one parent) → `base_commit` = the merge commit's first parent, `kind=squash`. A merge commit (two parents) → first parent, `kind=merge`. Anything else → `kind=unknown`. `base_sha_reported` is `base.sha`, and `landed` lists the commits.
- `get_file(path, ref)` returns the raw bytes (base64-decoded from the contents API).
- `clone_url()` is `https://github.com/o/r.git` with no userinfo, whether or not the source has auth.

**Deps.** C3. **Base.** C3.

**Out of scope.** Rebase-merge detection beyond `unknown`, LFS.

#### C5 — Metadata gate, listing window and skip set (M)

**Goal.** `src/assay/collect/gate.py` and `window.py`. Six criteria with the codes `not_merged`, `merge_target`, `no_linked_ticket`, `no_test_change`, `path_filtered`, `before_cutoff`. The window starts at `last_merged_at − watermark_overlap`, or at `cutoff_date` 00:00 UTC on a first run. The skip set is any known `task_id` (a record of any status; after C9, also a decision row — until C9 the tests use records of every status, including `pending_review` and `candidate`). `merged_at ≥ cutoff_date` 00:00 UTC.

**Files.** `src/assay/collect/gate.py`, `src/assay/collect/window.py`, `tests/test_collect_gate.py`.

**Acceptance tests.** Fake source + real `FileCatalog` in tmp.
- Each criterion rejects on its own with its code: `not_merged`, `merge_target` (and a `merge_targets` branch passes), `no_linked_ticket` (tracker `none` passes), `no_test_change`, `path_filtered` (include and exclude), `before_cutoff` (23:59:59 UTC the day before is rejected; 00:00:00 UTC on the cutoff date is kept).
- Default `test_paths`: a path matches when any segment is exactly `test`, `tests`, `testing` or `e2e`, or the final component matches `test_*` or `*_test.*`. Matches `tests/a.py`, `pkg/test_x.py`, `e2e/x.js`, `testing/y.py` and `x_test.go`; does not match `contest/a.py` or `latest.py`.
- Criteria that need no diff are checked first: a `before_cutoff` or `merge_target` reject makes no `get_diff` call (fake call log).
- The window `since` equals `watermark.last_merged_at − 7d`, and a first run uses the cutoff at 00:00 UTC.
- Pulls whose `task_id` the catalog already holds — including `pending_review` and `candidate`, not only settled statuses — are skipped before any fetch.
- Each outcome is returned as `(pull_number, code)`.

**Deps.** C1. **Base.** C4 (linear stack).

**Out of scope.** Ticket linking (E1), the journal (E4), writing decision rows (C9/C11).

#### C6 — Diff split into a gold patch and a test patch (L)

**Goal.** `src/assay/collect/diffsplit.py`: a pure function from `list[PatchFile]` + `test_paths` to (test patch, gold patch) unified diffs, or a rejection code. Uses the same default matcher as C5 (including the default when `test_paths` is empty).

**Files.** `src/assay/collect/diffsplit.py`, `tests/test_diffsplit.py`.

**Acceptance tests.**
- Test-path files go to the test patch and the others to gold, using the C5 default matcher (`pkg/test_x.py` is a test file; `contest/a.py` is gold). Each output starts with `diff --git` and keeps file order.
- No gold file → `empty_gold_patch`. No test file → `empty_test_patch`.
- A binary file in the test patch → `binary_test_patch`. A binary in gold → `binary_gold_patch` (MVP rejection in this slice; the head fetch is E5).
- Renames and deletions produce headers that `git apply --check` accepts (checked in C7's tests).

**Deps.** D2. **Base.** C5 (linear) or D2 (parallel line).

**Out of scope.** The `split_ambiguous` heuristic (deferred), the binary gold fetch (E5).

#### C7 — Git operations on real temporary repositories (M)

**Goal.** `src/assay/git.py`: `clone(url, dest)`, `checkout(repo, sha)`, `apply_check`/`apply(repo, patch)` and `export_tree(repo, dest)` (no `.git`). `tests/conftest.py` gets a `git_repo` fixture with isolated config (`GIT_CONFIG_GLOBAL=/dev/null`, a fixed author and date).

**Files.** `src/assay/git.py`, `tests/test_git.py`, `tests/conftest.py`.

**Acceptance tests.**
- `checkout` at the base commit leaves files as of that commit, and a later file is absent.
- `apply_check` returns `True` for a patch that applies, and `False` plus git's message for one that doesn't. `apply` changes the tree.
- `export_tree` output has no `.git` and matches `git ls-tree` at the base.
- The argv of every git call is captured; none contains a URL with userinfo.

**Deps.** D2. **Base.** C6.

**Out of scope.** Shallow-history snapshots (E6), credential injection (E3).

#### C8 — `pytest_json` parser, A/B/C validation and flake repeats (M)

**Goal.** `src/assay/parsers/pytest_json.py` and `src/assay/collect/validation.py`. A `TestRunner` protocol `(image_digest, tree, test_cmd, timeout) -> (exit_code, log)` with a scripted fake. Runs A once, then B and C `flake_runs` times each, with policy `instance`. G1, G2 and G3 come out as booleans. Rejection codes follow COLLECTOR §5.5. Test-id comparison is case-fold plus trim only: `Tests/Test_X.py::test_y` and `tests/test_x.py::test_y` compare equal. A class segment is not dropped; `Tests/Test_X.py::Test_Y::test_y` is not the same test as `tests/test_x.py::test_y`.

**Files.** `src/assay/parsers/pytest_json.py`, `src/assay/collect/validation.py`, `src/assay/testing/fake_testrunner.py`, `tests/test_parsers.py`, `tests/test_validation.py`, `tests/fixtures/logs/`.

**Acceptance tests.**
- The parser maps a recorded `--json-report` (passed, failed, skipped, error) to PASSED, FAILED, SKIPPED or NONE. Ids are case-folded and trimmed: `Tests/Test_X.py::test_y` equals `tests/test_x.py::test_y`. An empty report or a non-JSON log → `UnparseableLog`. A `PASSED x::y` line printed outside the JSON gives no status.
- With A all-pass, B failing two and C all-pass → F2P is exactly those two and P2P the rest. All four lists are returned.
- `flake_runs: 3` → exactly 7 runner calls, in the order A, B×3, C×3. With `5` → 11.
- Rejections: no FAILED→PASSED → `no_fail_to_pass`; PASSED→FAILED → `regression`; PASSED→NONE → `abnormal_transition`; different test-id sets in B and C → `unstable_test_ids`; one F2P test varying across repeats → `flaky` naming the test; a runner timeout → `timeout`, and no further calls are made; runner exit 125 or an install failure → `env_install`; a log that reports no test case, whatever the exit code → `build_failure`; an unparseable log → `unparseable_log`. A pre-fix collection or import error that means the tests reference symbols first introduced in the gold patch is `tests_reference_new_symbols` (the only name for that rejection; there is no `pre_fix_collection_error`).
- A FAIL→FAIL test that varies does not reject.

**Deps.** D2. **Base.** C7 (linear) or D2 (parallel line).

**Out of scope.** `flake_policy: test` (E7), the static new-symbol check, the auto-generated-name heuristic, `parallel_tests` flagging, `mocha_json` (deferred).

#### C9 — Catalog: decisions table, catalog meta, upsert fix, `candidate→admitted` (M)

**Goal.** Migration `0003`: a `decisions` table and `catalog_meta` (`canary_id`). `record_decision` / `get_decision`. `known_task_ids(source_id)` returns record ids of every status plus decision ids for that source. Upsert equality ignores `collected_at`/`updated_at` and keeps the stored `collected_at`. `_TRANSITIONS` gains `candidate→admitted`. Do not invent a new errors module; add nothing to `catalog/errors.py` unless a new error is required.

**Files.** `src/assay/catalog/migrations/0003_decisions.sql`, `src/assay/catalog/store.py`, `tests/test_catalog_store.py`.

**Acceptance tests.**
- `record_decision(task_id, outcome="rejected", code="empty_gold_patch", stage="split", …)` round-trips. A second decision for the same id replaces it. A decision for an id that also has a record is refused.
- `known_task_ids` returns record ids of every status (including `pending_review` and `candidate`) plus decision ids for that source only, and not another source's ids.
- `canary_id` is created on first open, is stable across reopen, and differs between two catalogs. It is a GUID.
- Re-upserting a record that differs only in `collected_at` returns the stored row with `updated_at` unchanged.
- Opening a version-2 catalog migrates to 3 and keeps its records and watermarks.
- `candidate→admitted` is allowed. Every other pair from the old table is still refused (parametrized over the full status matrix, including `candidate→pending_review` and `candidate→rejected`).

**Deps.** D2. **Base.** C8 (linear) or D2 (parallel line).

**Out of scope.** Review store, journal tables, `source_status` updates, loader checks for auto mode (C13).

#### C10 — Record assembly: statement, content hash, size, structural check, admission (M)

**Goal.** `src/assay/collect/record.py`. Statement from the PR title and body with HTML comments stripped (COLLECTOR §7 row 1), `statement_source: pull_request`, and the catalog's `canary_id` appended once, only when the stripped title and body do not already carry it. `content_hash` over (`base_commit`, test, gold) with length-prefixed fields. Size from the locked thresholds below. Structural check. Status from review config: `required: true` → `pending_review`; `required: false` + `mode: auto` → `admitted` via `candidate→admitted`. Blobs written and the record upserted. An existing `content_hash` from another task id → a decision `duplicate` with `duplicate_of` = the older id, and no record. `collector_version` is `assay.__version__`.

Locked size thresholds (highest bucket any signal reaches):

| Signal | xs | s | m | l | xl |
|---|---|---|---|---|---|
| Gold-patch lines added + removed | ≤15 | ≤50 | ≤200 | ≤500 | else |
| Files touched | ≤2 | ≤5 | ≤15 | ≤30 | else |
| F2P count | =1 | ≤3 | ≤8 | ≤20 | else |

**Files.** `src/assay/collect/record.py`, `tests/test_collect_record.py`.

**Acceptance tests.**
- A passing candidate → a record whose blob refs resolve to the stored statement, test and gold patches, with F2P/P2P equal to the validation result.
- The statement contains no `<!-- … -->` text and carries the catalog's `canary_id` exactly once — appended as the last part only when the stripped title and body have none (a body that has it keeps its own copy).
- `content_hash` changes when any of the three inputs change, is equal in a fresh subprocess, and ("ab","c") ≠ ("a","bc").
- Size boundaries are tested on both sides of each locked threshold (lines, files, F2P count); the recorded size is the highest bucket any signal reaches.
- Structural reject: a patch not starting with `diff --git` → decision `structural_patch`, no record.
- An existing `content_hash` from another task id → a decision `duplicate` with `duplicate_of` = the older id, and no record.
- Provenance: `collector_version == assay.__version__`, `config_hash == config_hash(effective_source_config(...))`, and visibility, tenant and data_classification copied from the source.
- A `ReviewConfig(required=True)` (the default) → `pending_review`. A `ReviewConfig(required=False, mode="auto")` → `admitted`. These tests build the dataclasses directly; YAML-level rejection of illegal auto combinations is C13.
- Re-assembling with unchanged inputs leaves `updated_at` unchanged (and keeps the original `collected_at`).

**Deps.** C6, C8, C9. **Base.** C9 (after C6–C8 are merged into that line).

**Out of scope.** Tracker statements and hints (E1), §7 rows 3–9 (deferred), `verification_tier` (E8), adding `allow_pull_statement` or size knobs to the schema.

#### C11 — `collect_source` pipeline (library) with lease and watermark (M)

**Goal.** `src/assay/collect/pipeline.py`. For one source: acquire lease → window → list → skip (`known_task_ids`) → gate → diff → split → clone/checkout → validate (injected runner) → assemble a record or `record_decision` → advance the watermark. The lease TTL is 10 minutes plus the source's test_timeout, renewed before each candidate and before every runner call. Bounded by `max_pulls_per_run`. Listing is ascending. The watermark advances to the last pull before the first unsettled one (no record and no decision) and never moves backwards. C11 uses `acquire_lease` / `release_lease`; it does not invent another lease.

**Files.** `src/assay/collect/pipeline.py`, `tests/test_collect_pipeline.py`.

**Acceptance tests.** Fake source, fake runner, real git fixture repo, tmp catalog.
- One source with 3 pulls (1 good, 1 `no_test_change`, 1 `no_fail_to_pass`) → 1 record and 2 decisions, and the watermark ends at the newest pull.
- A second run with no new merges makes no `get_diff` calls and changes no rows. A `pending_review` record and a decision row from the first run are both skipped.
- A pull merged after the first run is the only one processed by the second.
- `max_pulls_per_run: 2` with 3 eligible pulls → the watermark stops at the 2nd, and the next run processes the 3rd.
- A runner raising mid-candidate (simulated crash) → no record and no decision for that pull, the watermark stays before it, and the next run re-processes it.
- A run longer than the TTL (fake clock) still holds the lease because it is renewed, so a second catalog's `acquire_lease` gets `unavailable`. After release it gets `acquired`. If renewal is skipped, the second catalog can take the lease after expiry.
- Watermark monotonicity: the pipeline never writes an older watermark.

**Deps.** C4, C5, C7, C10. **Base.** C10.

**Out of scope.** Concurrency across sources, the journal and `resume` (E4), the CLI (C13).

#### C12 — Docker `TestRunner` for a prebuilt image (M)

**Goal.** `src/assay/docker.py`, a thin wrapper with an injectable process runner. `DockerTestRunner` runs `docker run --rm --network none -v <tree>:/work -w /work <image@digest> <test_cmd>` with a timeout. It resolves `environment.image` to `sha256:` via `docker image inspect`.

**Files.** `src/assay/docker.py`, `src/assay/testing/fake_docker.py`, `tests/test_docker.py`, `tests/integration/test_environment_docker.py` (opt-in).

**Acceptance tests.**
- On the fake process runner: the argv has `--network none` and the digest reference (never a tag), and the child env has no `ASSAY_*` or token variables (distinctive secret).
- A timeout kills the container and returns the `timeout` outcome.
- `inspect` output → `EnvironmentRef.image_digest`. A tag-only `image` is rejected before any run.
- `@integration`: pinned `python:3.11-slim@sha256:…` runs `python -c 'print(1)'`, and the recorded digest equals `docker inspect`.

**Deps.** C8 (protocol). **Base.** C11.

**Out of scope.** Dockerfile builds and lint (E2), resources and limits beyond a timeout, the lockfile cheap path (deferred).

#### C13 — `assay collect` CLI, exit codes, and auto-mode config validation (M)

**Goal.** The `collect` subcommand on `src/assay/cli.py` (still a single module; the run loop lives in `src/assay/collect/run.py`, the adapter seams — `github` plus tracker `none` in this batch — in `src/assay/collect/registry.py`). Exception-to-exit mapping: 0 success, 1 usage or config, 2 per-source errors, 3 `RateLimitAbandoned`, 4 catalog unavailable / unwritable / `CatalogSchemaTooNew` / `CatalogSchemaGap`. Usage errors exit 1, not argparse's 2 — with one deliberate exception: bare `assay` with no command is argparse's own usage error and exits 2 with a usage message, as argparse convention has it. The loader rejects `review.mode: auto` unless every source is `visibility: public`, rejects `review.required: true` (or omitted) together with `mode: auto`, and refuses two sources on the same repository with different hosts. C13 also tightens the T01 help test so `assay --help` lists `collect`.

**Files.** `src/assay/cli.py`, `src/assay/collect/registry.py`, `src/assay/collect/run.py`, `src/assay/config/schema.py`, `src/assay/config/secrets.py`, `src/assay/collect/record.py`, `tests/test_cli.py`, `tests/test_config.py`, `tests/test_collect_cli.py`.

**Acceptance tests.** CLI through the console entry point, with fakes injected via the registry; loader tests in `tests/test_config.py`.
- Two sources → both processed, exit 0. `--source a` leaves b's watermark untouched.
- A config error (unknown provider, an inline token) → exit 1 and nothing written. An unknown flag → exit 1 and a usage message; bare `assay` with no command → exit 2 (argparse's convention) and a usage message.
- Loader: `mode: auto` with a private or held_out source → `ConfigError`. `required: true` (or omitted) + `mode: auto` → `ConfigError`, even if every source is public. `required: false`, `mode: auto`, all sources public → loads, and collect admits. `mode: human` (default) with a private source still loads.
- One source's provider raising an auth error → exit 2, and the other source is still processed.
- `RateLimitAbandoned` → exit 3. An unwritable catalog, `CatalogSchemaTooNew`, or `CatalogSchemaGap` → exit 4. The exit-4 tests may build those exceptions directly; they must be `isinstance(..., CatalogError)` with the F4 `.code` values (`catalog_schema_too_new`, `catalog_schema_gap`).
- `--dry-run` prints per source whether the credential reference resolves (yes, no, or none needed when the source names no credential reference) and writes nothing.
- The lease is held by another run: `--no-wait` → exit 0 immediately; a waiting run polls each second per source until the lease frees, so a source whose lease was taken between sources waits it out and then runs.
- Stdout and stderr never contain a distinctive secret set in the env.
- `assay --help` lists `collect`.

**Deps.** C11, C12. F4 is already on main. **Base.** C12.

**Out of scope.** `status` and `resume` (E4), `catalog`/`source`/`review` commands (E9, E10, E8), F5 (independent).

### Collector, after the slice

These complete the collector MVP in COLLECTOR §14. They start after C13 unless a narrower dep is listed.

#### E1 — Tracker interface, `github_issues`, linking, `allow_pull_statement` (M)

**Goal.** The `IssueTracker` ABC and dataclasses of COLLECTOR §4, the `none` and `github_issues` trackers, and the three-step linking rule. Adds `issue_tracker.allow_pull_statement` (default `false`) to the config schema.

**Files.** `src/assay/trackers/base.py`, `src/assay/trackers/linking.py`, `src/assay/trackers/none.py`, `src/assay/trackers/github_issues.py`, `src/assay/testing/fake_tracker.py`, `src/assay/config/schema.py`, `tests/test_trackers.py`, `tests/test_config.py`.

**Acceptance tests.**
- Closing-reference events win over a regex match in the title; `link_sources` records only the step that produced the key. A keyword reference inside an HTML comment is not found.
- Several keys with no `project_keys` yield `link_ambiguous`. A 404 yields `None`, not an exception.
- Hints are ticket comments written strictly before `first_commit_at`, a comment counting at the later of its `created_at` and its `updated_at` (an edited comment's body is its current text, so an edit after the first commit is post-commit content); a comment 1 second later is excluded.
- `none` returns an empty ticket list and `statement_source: pull_request`. With `allow_pull_statement: true` a pull that has no ticket is kept and uses the PR text; the default `false` still yields `no_linked_ticket` when a tracker other than `none` is configured.

**Deps.** C13. **Base.** C13.

**Shipped (2 Dec 2026).** The interface is a `Protocol`, not an ABC: a *candidate* (repo, pull number, title, body, commit messages, `first_commit_at`) goes in; `resolve` answers `Resolved` (ticket, `link_sources`, hints) or `None`, and `link_keys` is the pure half the gate asks. There is no `trackers/none.py` — the registry wires `none` to no tracker object at all, so its behaviour is byte-identical to C13's. G17 decided: `TrackerInfo.ticket_id` stays singular; several closing references pick the first in scan order, and several regex keys that both count after the `project_keys` filter are a `link_ambiguous` gate skip — the filter decides which keys count, not which wins; aggregation stays out of scope. The closing keyword set is built in (a deviation from COLLECTOR §4, which wants it configurable; revisit when E11 needs it — E11's jira adapter leaves the step out, see its Shipped note). Full issue-URL closing references are not read; `link_patterns` covers them. Regexes come from `issue_tracker.link_patterns`, falling back to the source's `pull_links`. Hints are the comments written strictly before `first_commit_at` — a comment counting at the later of its `created_at` and its `updated_at`, so an edited comment cannot leak post-commit text — bodies trimmed and blank-line joined into one blob, stored only when `include_hints` is on. A tracker failure rides the provider error taxonomy (exit 2, or 3 abandoned), and the run opens with one repo probe per source (E1 fix, 2 Dec 2026): a GET on the tracker's repo endpoint — `GET /repos/{owner}/{repo}` on the tracker's api root, the tracker's credential — before the first candidate links, never re-probed for a resumed or retried candidate; refused at 401, 403 or 404 (a deleted or misconfigured tracker repo), the source aborts with nothing written, no decision recorded. Past a good probe, only a 401 or 403 on the ticket read aborts; a 404 — a ticket gone — is `None` again, the "404 → None" above, so the pull skips as `no_linked_ticket` and a deleted issue cannot stall its source any more.

**Out of scope.** Jira (E11). Multi-ticket records unless the singular `TrackerInfo.ticket_id` question (G17) is decided first.

#### E2 — Dockerfile environment and static lint (M)

**Goal.** Build or reuse one image per source from the configured Dockerfile, pin it by digest, and lint the recipe (COLLECTOR §5.4). Uses the C12 docker wrapper.

**Files.** `src/assay/collect/environment.py`, `src/assay/docker.py`, `src/assay/testing/fake_docker.py`, `tests/test_environment.py`, `tests/integration/test_environment_docker.py` (opt-in).

**Acceptance tests.** The fake docker records commands and returns scripted output.
- A Dockerfile source builds an image tagged from the source id; the returned `EnvironmentRef` carries the digest reported by the inspect call, never a mutable tag. An unchanged Dockerfile reuses the recorded digest without a build.
- Lint refuses to build when the Dockerfile copies a test path (`COPY tests`), the base image is not pinned by digest, or a Python requirement is unpinned.
- A build failure raises `env_install` carrying the tail of the build log and no secret value.

**Deps.** C12. **Base.** E1 or C13.

**Out of scope.** The lockfile cheap path (deferred), `assay env suggest`, package mirrors, image-cache eviction, repo-level shared images.

**Shipped (2 Dec 2026).** `assay.collect.environment` owns the pure lint (`lint_dockerfile`), the recipe read (`linted_dockerfile`), the staged context (`staged_context`) and the staged build (`build_recipe`), and `docker.build_image` owns the build+pin; `assay.testing.fake_docker.FakeDocker` is the scripted daemon behind both. The lint parses instructions with continuations joined (per-piece line numbers kept), skips comments and parser directives, strips a UTF-8 BOM, matches keywords case-insensitively, and re-dispatches `ONBUILD`; the rules and their accepted spellings are as COLLECTOR §5.4 now documents them, with all findings reported in line order — the refusals (`unpinned_base`, `unpinned_pip`) exit 1 (one config-error line per finding) before the catalog exists, and the advisories (`network_fetch`: an `ADD` of a URL, a `RUN` invoking `curl`/`wget`/`git clone` at a command position) are typed warnings the run prints to stderr and proceeds past. The review's test-leak findings are fixed at the root, not in the parser: the build never runs from the recipe's own directory — `staged_context` copies the context into a temporary directory minus every test path (test-named directories at any depth, every file `is_test_path` flags — the default matcher and the source's `test_paths` beside it — and the caller's `exclude` entries; symlinks never copied or followed), `build_recipe` hands docker the staged copy of both context and recipe text (the bytes the lint read, no re-read, no TOCTOU), and deletes the staging on every exit, a build failure included. A relative `environment.dockerfile` resolves against the config file's directory, which the CLI hands `run_collect` as `config_dir` (a direct caller without one falls back to the working directory). The build runs when the source runs, before its pipeline: `docker build --file <staged> --tag assay-<source id> <staged>`, the CLI's scrubbed child env, nothing secret in argv, a 30-minute box; `docker image inspect` of the tag then hands the record's `Id` through `docker._pinned` — the same pin `environment.image` goes through — so the pipeline proceeds exactly as with a prebuilt image, with `dockerfile_ref` holding the recipe's own `sha256:`. A build failure is that source's error (exit 2, other sources still running): the `RunnerInstallError` message carries the merged log's tail (last 40 lines, at most 4096 characters) scrubbed through `config.redact.scrub` with the run's resolved credential values. Deviations from the plan's acceptance list: cross-run reuse of an unchanged Dockerfile is the v2 cheap path and stays unbuilt (one build per source per run); the lint's test-leak refusals (`copy_tests`, `copy_context`) were dropped for the staged context, which holds no test path for any `COPY` spelling to name. Open calls: heredoc `RUN` bodies are not scanned; pip matching is case-sensitive (a lowercase `pip` is what a build would run); `pkg==1.*` counts as unpinned; per-candidate test files are unknown at build time, so `exclude` is wired with nothing — the source's `test_paths` are wired into the staging beside the default matcher, and the any-depth directory/pattern removal carries the isolation; a real-docker behaviour test exists (`tests/test_docker_integration.py`, `integration` marker, needs `ASSAY_TEST_BASE_IMAGE` — a digest-pinned base with a shell) and skips wherever docker or the variable is absent.

#### E3 — Private sources: git credential helper, token auth to API (M)

**Goal.** The git credential helper (`assay git-credential`, used through `git -c credential.helper=…`) and token auth to the API, so a private source can be cloned and listed. The helper answers git's credential protocol on stdin from the named environment variable.

**Files.** `src/assay/transport/gitauth.py`, `src/assay/cli.py`, `tests/test_gitauth.py`.

**Acceptance tests.**
- The helper answers the git protocol from the named env var. A missing variable produces no password and exits non-zero.
- The argument vector handed to any `git` subprocess never contains a credential value (asserted on a captured argv with a distinctive secret).
- Token auth to the API uses the resolved credential; a distinctive secret never appears in an error `str` or `repr`.

**Deps.** C13. **Base.** E2.

**Landed (2 Dec 2026).** `assay.credential_helper` (run as `python -m assay.credential_helper <ENVVAR> get`; the `gitauth` file name below became a module of its own, and the `assay` CLI parser is untouched), `git.clone(..., credential_env=...)` wiring it per call through `GIT_CONFIG_COUNT`, `collect_source(..., clone_credential_env=...)` fed from the host token's variable name, `SourceConfig.api_base_url` with the https-root loader check and the two-API-bases refusal, and the github provider root override. Inherited proxy variables are stripped from git's environment. Open call: no `protocol.allow` defence in depth — it conflicts with the existing neutral-`GIT_CONFIG_*` pin and `GIT_ALLOW_PROTOCOL` outranks it (COLLECTOR 5.2).

**Out of scope.** GitHub App authentication (`auth.method: app`).

#### E4 — Run journal, `assay collect status` / `resume` (M)

**Goal.** A journal per run, with no secret values written to it. `assay collect resume` re-enters at the first unfinished candidate without re-listing finished pages. `assay collect status --json` reports funnel counts.

**Landed (2 Dec 2026).** `assay.collect.journal`: one append-only JSON-lines file per run at `<catalog>/state/<run id>.jsonl`, the run id being the run's existing lease holder; every line flushed as written, scrubbed of the run's resolved credential values (variable names only), a torn last line dropped on read. `collect_source` journals listing pages (chunks of 100 pulls, the last pull's `merged_at` as cursor), candidate starts and finishes, and source ends; the run journals `run_start`, `run_end` (`finished` for exit 0/2, `aborted` for exit 3) and the `resumed` line. `assay collect status --config F [--run ID] [--json]` reports the state (`running` = no run end and a live lease, `interrupted` = no run end and a lease gone, else the `run_end` state) and the funnel (listed, candidates, skips by reason, admitted, rejected, duplicate, aborted) per source and total, through the new `FileCatalog.lease_holder`. `assay collect resume --config F [--run ID]` refuses finished runs, config-digest mismatches and live foreign leases (exit 1), re-takes the lease under the same run id, lists each source from its last finished page cursor (decided pulls drop out through the existing skip set) and appends a `resumed` line, reproducing an uninterrupted run's rows. A journal write failure warns once on stderr and never loses the run. Defaults on ambiguity: both subcommands take a required `--config` (the journal carries no config path); a written record counts as `admitted` whatever its admission status (E8 refines); `duplicate` is an extra stable funnel key.

**Files.** `src/assay/collect/journal.py`, `src/assay/cli.py`, `tests/test_collect_journal.py`, `tests/test_collect_cli.py`.

**Acceptance tests.**
- The journal for a run records stage progress and contains no secret values (a distinctive env value is absent from the file).
- `resume` re-enters at the first unfinished candidate and does not re-list finished pages (fake source call log).
- `status --json` reports funnel counts per source and stage.

**Deps.** C13. **Base.** E3.

**Out of scope.** `--recheck`.

#### E5 — Binary gold file fetched at `head_sha` (L)

**Goal.** A binary path in the gold patch is fetched as a blob at the PR's `head_sha` and stored beside the diff, instead of being rejected as `binary_gold_patch`. A binary in the test patch is still rejected as `binary_test_patch`.

**Files.** `src/assay/collect/diffsplit.py`, `src/assay/collect/record.py`, `tests/test_diffsplit.py`, `tests/test_collect_record.py`.

**Acceptance tests.**
- A binary gold file is stored as a blob beside the diff and the candidate is not rejected as `binary_gold_patch`.
- A binary in the test patch is still rejected as `binary_test_patch`.

**Deps.** C10. **Base.** E4.

**Out of scope.** LFS.

**Landed (2 Dec 2026).** `split_diff` keeps every code but one: a gold file the host marks `is_binary` becomes an entry in the split's new `gold_binaries` tuple (a gold file with no text that is *not* marked binary — a pure rename, an empty added file — still rejects `binary_gold_patch`, re-read as `no_patch_text` by 5.8). New `assay.collect.binary_gold` reads each entry from the run's cache clone at `merge_commit_sha` (`git ls-tree -z -l` then `git cat-file blob`, through `assay.git`'s hardened environment, never a second network fetch), refusing with `no_patch_text` (renamed binary, empty added file), `binary_gold_patch` (symlink, submodule), `git_error` (added/modified but absent from the head tree), `unsafe_binary_path` (absolute or `..` path) or `gold_too_large` (over 5 MiB per blob or 20 MiB per record together, hard-coded per Q5; == cap kept, +1 refused; sizes read from `ls-tree` before any byte). `materialize` writes the fetched bytes and modes into the candidate work tree and the with_fix tree before `tree_mismatch`, and removes deleted entries, so text patch plus blobs rebuild the merge tree exactly. `TaskRecord.gold_binaries` (defaulted, no schema bump) carries `GoldBinary(path, mode, sha256, size, status)`; blobs go through `put_blob` (dedup free, read-back verified). LFS pointers are kept as their pointer text; TaskSpec is unchanged, so an export (E6) does not carry binaries yet.

#### E6 — Shallow-history snapshot (L)

**Goal.** When a harness needs git, the collector builds a shallow history that stops at `base_commit`, with remotes removed (COLLECTOR §5.2).

**Files.** `src/assay/git.py`, `tests/test_git.py`.

**Acceptance tests.**
- An export with history has no commit after `base_commit` and no remotes.

**Deps.** C7. **Base.** E5.

**Out of scope.** None beyond the slice already deferred.

**Landed (2 Dec 2026).** New per-source option `snapshot.history: none|shallow` (default `none`: today's export, no `.git`, byte-identical; the three golden config digests moved because the field takes part). `git.export_history(repo, dest, base_commit, *, depth=1)` builds the shallow snapshot as a fresh `git init --template=` repository (which copies no hooks) whose history is one `fetch --depth` by commit id from the source repository over the local path — `uploadpack.allowAnySHA1InWant` passed through the call's `GIT_CONFIG_COUNT` environment, never the network — then `checkout --detach` at the base, then `FETCH_HEAD`, reflog and hooks purged and `gc --prune=now`. Guarantees, all asserted through the git CLI in the tests: `HEAD` is the base commit kept verbatim (tree, message, author, committer — nothing normalised); the working tree equals `export_tree`'s and the index is clean; `rev-list --all` is the base plus its ancestors within `depth`, the cut recorded in `.git/shallow`; `cat-file -e` on a descendant fails and `rev-list --all --objects` lists none of them; `git remote` empty and no `remote.*`/`branch.*`/url config; no refs of the collector's making, no reflog, no stash, no `FETCH_HEAD`/`ORIG_HEAD`, no hooks, and no `user.*` or other config from the host or the source repository. A base that is not a commit of the source is refused at `cat-file` before anything is built (nothing created on any refusal); a non-empty destination raises `FileExistsError`; a non-hex id or a `depth` below 1 raises `ValueError`. The pipeline swaps the snapshot step on `snapshot.history == "shallow"`, exporting from the candidate's full clone; a non-transient GitError decides the pull `rejected git_error` at stage `split`, like the checkout beside it. `depth` stays a code parameter — no config knob. A `git clone --depth` of the cache was rejected as the construction: it cuts the tip's window, not the base's, and fails whenever the base is not the tip — the case the option exists for. Residual risk is documented in COLLECTOR 5.2. Changed the same day (2 Dec 2026): under `shallow` the two smoke trees are snapshots too — each with_tests/with_fix tree is built by the same `git.export_history` (same history ending at the base, same object set, no remote) before its patch is applied, and the patch lives on the working tree alone, committed nowhere; the `none` path is untouched and byte-identical, no `.git` in any tree. The shallow step's own GitError handling is pinned at the pipeline level: non-transient decides `rejected git_error` at `split`, transient (timeout, `OSError` underneath, disk-full stderr) aborts with nothing recorded. Fixed the same day (E6-fix2): exporting the history into each smoke tree and overlaying the patch left files the patch deletes behind, so the export now runs once into a scratch directory — removed on every exit — and only its `.git` is copied into the two smoke trees; their working trees are the plain repo export the `none` path builds, deletions included, and the smoke export's GitError decides like the base export's.

#### E7 — `flake_policy: test` (L)

**Goal.** Under `flake_policy: test`, varying tests are pruned from F2P and P2P, the record is marked `flake_pruned: true` and must go to review; an empty F2P list after pruning rejects as `flaky`.

**Files.** `src/assay/collect/validation.py`, `src/assay/catalog/records.py`, `tests/test_validation.py`.

**Acceptance tests.**
- Varying tests are pruned, `flake_pruned: true`, and the record is routed to review.
- Empty F2P after pruning → `flaky`.

**Deps.** C8, E8. **Base.** E6 (landed on the E6 tip; E8 has not run yet).

E7 stacks on E8, not E6: pruned F2P/P2P tests must be routed to review, and E8 is the sign-off queue. Shallow-history snapshots (E6) are unrelated.

**Landed (3 Dec 2026), on the E6 base with the E8 follow-up below.** `validate` accepts `flake_policy: test` beside `instance` (any other value still raises `ValueError` before a run, message updated). Under `test`, the compare's flaky bucket — every test that varies across the B or C repeats and passes in some C repeat, plus any id a run itself reported twice with two outcomes (disputed), the same evidence `instance` rejects on — becomes the prune list: dropped from F2P and P2P alike, published sorted on the `Validated` as `flake_pruned` / `flake_pruned_tests` and carried into the record and its validation blob. Pruning recomputes nothing and hides nothing else: a regression or abnormal transition on the remaining tests still rejects, a test that varies but never passes stays in `varying` in no list and prunes nothing, and pruning that empties the F2P list rejects as `flaky` at the same code and stage as `instance`, with the dropped ids in the detail. `assemble` never auto-admits a pruned candidate: `review.required: false` + `review.mode: auto` still admit everything else, a pruned record always lands `pending_review`. The loader already accepted the value (`FLAKE_POLICIES`), so no schema or golden-hash change. The journal's `candidate_finished` writes outcome `review` for a pruned record and `collect status --json` counts a new `review` funnel bucket beside `admitted` (two stable-key expectations updated). **E8 follow-up.** The routing uses the existing `pending_review` admission state; the queue that records the reviewer's verdict — and E8's rule that pruning an F2P test needs a reason — attaches to it when E8 lands. A pruned record's reviewer-facing reason is already on the record (`flake_pruned_tests`) and in the validation blob, so E8 needs no new collector field.

**Out of scope.** None.

#### E8 — Sign-off queue and `verification_tier` (M)

**Goal.** The human sign-off queue of COLLECTOR §12. Approve needs a bucket and a brief when severity > 0; pruning F2P needs a reason; reject → `review_rejected`; only pending items accept a verdict. Adds `verification_tier` on the record.

**Files.** `src/assay/review/queue.py`, `src/assay/cli.py`, `src/assay/catalog/records.py`, `tests/test_review.py`.

**Acceptance tests.**
- Approve of an item with severity > 0 needs a human bucket and a `requirements_brief`.
- Pruning an F2P test needs a reason; the record stores the pruned list.
- Reject moves the record to `rejected` with `rejection_code: review_rejected`.
- Only pending items accept a verdict; a second verdict on an already decided item is refused.

**Deps.** C13. **Base.** E6.

**Out of scope.** Multi-reviewer ensembling.

**Landed (3 Dec 2026).** The queue lives on the catalog: `FileCatalog.pending_review_items` lists the `pending_review` records by task id, and `FileCatalog.record_review_verdict` takes the whole verdict — reviewer, verdict, reasons, pruned ids, aware instant — plus the record-move as an `apply` hook, inside one `BEGIN IMMEDIATE` transaction with the audit row (migration `0005_review_verdicts`). Only `pending_review` accepts a verdict: missing ids, decision rows and decided records are refused with `NotPendingReview`, typed in `assay/review/errors.py`, and the CLI maps `ReviewError` to exit 2 (usage/config 1, catalog 4, as elsewhere). Severity is the documented MVP derivation (COLLECTOR §12): `html_comment` 1, `unclosed_html_comment` 2, flake-pruned 1, highest wins, unknown flags 0. Approve needs `--bucket` from `under_15_min`/`15_min_1_h`/`1_4_h`/`over_4_h` and a strip-surviving `--brief` exactly when severity > 0; the bucket records `human_minutes` as its representative value (10/30/120/300 — `Difficulty` refuses an origin without a time value, and that invariant's test is untouched). `--prune-f2p` needs `--reason`, must be a subset of the record's F2P, and is refused when it prunes all of them; the record keeps the pruned ids in `review_pruned_tests` and the reason in the audit row. Reject writes `rejection_code: review_rejected`; request-changes keeps the item pending and records the note. `verification_tier` (G16) is a closed set — `auto`/`reviewed`/`reviewed_pruned` — defaulting to None on pre-E8 and undecided records so nothing stored before moves; `assemble` stamps `auto` on the auto-admit path it already had. COLLECTOR's multi-reviewer paragraph names the v2 tiers (`auto_validated`/`human_verified`); the MVP set above is the documented default until ensembling lands.

#### E9 — `assay catalog list/show/retire` (M)

**Goal.** Catalog query and retirement commands. Filters by tenant, status and visibility. Retire keeps the blobs.

**Files.** `src/assay/cli.py`, `tests/test_catalog_cli.py`.

**Acceptance tests.**
- `list` filters by tenant, status and visibility.
- `show` prints the record, gates and blob-resolvable statement.
- `retire TASK_ID --reason TEXT` marks the record retired and leaves its blobs in the store.

**Deps.** C13. **Base.** E7.

**Out of scope.** `--from` / `--to` (v2, deferred from this task), `assay catalog revalidate`.

**Landed (3 Dec 2026).** The query and the retire live on the catalog: `FileCatalog.list_records(RecordFilter)` returns the records matching the filter — `tenant` and `source_id` exact, `statuses`/`visibilities` ORs inside the field and ANDs across, an absent field unconstraining, every status listed by default (`retired` included: retire is not delete) in task-id order — status and source matched in SQL, tenant and visibility (which live inside `record_json`) matched as the rows stream out, in the same order. `assay catalog list --config F [--tenant T] [--status S]... [--visibility V]... [--source ID] [--json]` prints `task_id  status  tenant  visibility` per line, or `{"records": [...], "count": N}` with stable keys (identity, status, tenant, visibility, difficulty size/bucket, `verification_tier`, timestamps) — metadata only, never a body; empty is `no tasks` at exit 0; an unknown `--status`/`--visibility` value is a usage error at exit 1 naming the valid values. `show TASK_ID` prints the record's metadata, gates, E8 verdicts, tier, retire reason and date when retired, and every blob reference with its byte size (statement, hints, patches, validation, gold binaries) — ids and sizes, never bodies; a dangling ref still shows, with size None; an unknown id exits 1. `retire TASK_ID --reason TEXT [--retired-by ID]` is `FileCatalog.retire`, the move and its `retirements` audit row (migration `0006`) in one `BEGIN IMMEDIATE` transaction: only `admitted` retires, anything else — an already-retired record included, so a second retire is refused, not a no-op — is `RetireRefused` at exit 2 writing nothing, an unknown id is `UnknownTask` at exit 1, the reason is stored stripped and a reason that survives no strip refuses the same way, `retired_at` carries the aware instant, and no blob is touched (the tests read every key back and verify its sha256 after the retire). `TaskRecord` gains `retire_reason`/`retired_at` with None defaults, so stored record JSON still loads and `content_hash` is untouched. Defaults on ambiguity: `--retired-by` falls back to the account running the command (`getpass.getuser()`, `unknown` where there is none); the record view also carries the retirement audit rows, not just the E8 verdicts; the file catalog over SQLite is the only backend, so the store tests are its. Every place that enumerates statuses already handles `retired`: the queue filters `pending_review`, `known_task_ids` takes any status, `task_ids_for_source` keeps admitted/rejected/retired as COLLECTOR §8 says, the funnel counts run outcomes (a retire happens outside a run), and no eval-set selection exists yet to exclude from — retired is excluded the way every non-admitted status is, by no consumer selecting it.

#### E10 — `assay source add/remove` with `keep` / `retire` (M)

**Goal.** Thin CLI wrappers over the T03 config edits. `remove --policy retire` retires admitted records of that source; `purge` is refused. After removal, the next collect run does not contact the host.

**Files.** `src/assay/cli.py`, `tests/test_source_cli.py`.

**Acceptance tests.**
- `remove --policy retire` retires admitted records and sets `source_status: removed`.
- `purge` is refused.
- The next run does not contact the host (fake provider call log).

**Deps.** E9. **Base.** E9.

**Out of scope.** `purge`.

**Landed (3 Dec 2026).** `assay source add --config FILE [--entry-file F] [--id/--provider/--repo/--host/--visibility/--tenant/--default_branch ...]` reads the entry — a source mapping, YAML or JSON — from `--entry-file` or stdin, merges the flags over it, validates it in memory through the same loader rules the file loads under (`assay.config.edit.add_source`, so a duplicate id, a second host for one repository, an inline secret or any bad value is answered with the loader's own messages), and rewrites the file atomically only then: temporary file + rename, mode kept, every other byte kept, the entry appended after the last one. Bad input exits 1 with the file byte-identical and no temporary file left; nothing builds a provider. The edit layer gained the two cases removals and re-additions need (with two config tests updated to the refusals that still exist — the flow-style `not a block-style list` one): dropping a config's last entry rewrites the list as `sources: []` instead of refusing, and adding to an empty list seeds a fresh block-style list. `assay source remove ID --config FILE [--policy keep|retire|purge] [--removed-by ID]` applies the flag, else the entry's `retention.on_remove`, else `keep`: `FileCatalog.remove_source` does the catalog half in one `BEGIN IMMEDIATE` transaction — migration `0007_source_removals` (one row per source id: policy, remover, aware instant, and the retired/cancelled/marked counts of the latest removal that did anything; a retry of the same completed removal keeps that row) — marking every record of the source `source_status: removed` (status, content hash and collection time unchanged), retiring its admitted records through the E9 path with reason `source_removed` under `retire`, cancelling its in-flight sign-off items as a reject with code `source_removed` and one `review_verdicts` audit row whose reviewer is `--removed-by`, and deleting the watermark (no persistent clone cache exists at this base — a run's cache clone lives in its own scratch workdir — so the watermark is the whole of COLLECTOR's step 4). The config rewrite happens after the transaction commits: a catalog failure leaves the file untouched; a rewrite failure is reported at exit 1 with the removal already recorded and a re-run finishing idempotently (a completed removal is the same `no source with id` exit 1 any unknown id gets); `purge` is refused at exit 2 writing nothing. `--removed-by` defaults to the account running the command. The next run reports each recorded removal for a source the config no longer names (`source <id>: removed (policy <policy>), not contacted`) and journals one `source_removed` event; the removed source's provider is never built and a scripted transport sees zero requests; `collect status` is unchanged (stable report keys; the removed source appears by its absence). Defaults on ambiguity: cancel = reject with code `source_removed` (a matrix-allowed move, documented in COLLECTOR §11); the removal row is replaced only when the pass did something or no row exists yet (a no-op removal with a different policy keeps the earlier summary; a retry of the same completed removal keeps it byte for byte), a record the pass moved is stored even when its `source_status` already said removed, and a blank or non-UTF-8 remover id is refused at exit 2 (an omitted `--removed-by` still defaults to the OS account) and the name is scrubbed of resolved credentials before it reaches an audit row. Follow-up (same fix): `source add` refuses, at exit 2 before anything is written, any override value or parsed-entry string that does not round-trip UTF-8 — a surrogate written into the config used to come back as an entry no command could name again. Open calls: `purge` (out of scope), and an entry that disappears from the config without `assay source remove` gets no policy applied yet — detection is a follow-up, `keep` the effective default until then.

#### E11 — Jira Cloud tracker (M)

**Goal.** Jira Cloud tickets with development-panel links, ADF-to-text conversion, and comment cutoffs (COLLECTOR §4).

**Shipped (19 Dec 2026).** The interface is E1's Protocol, not COLLECTOR §4's ABC: `resolve` answers the ticket, `link_keys` is the pure half the gate asks, and `probe` is the run's one site read — `GET /rest/api/3/myself` per source per run, before the first candidate links; refused, the source aborts with nothing written. The ticket maps the REST v3 issue: key, summary, description (ADF converted to plain text by `src/assay/trackers/adf.py`, a total reader — empty text for anything that is not a document, the typed refusal past 64 levels of nesting, a lone surrogate read as U+FFFD), status name, created time (Jira's `+0000` spelling included) and project key; `dev_links` carries the development panel's pull requests, read best-effort from `/rest/dev-status/1.0/issue/detail` — a panel that cannot be read, or one of another shape, decides nothing. A panel pull that is the candidate's pull in the candidate's repository makes the link source `dev_panel` and wins over the regex; the gate's linking itself stays pure (the configured patterns, falling back to the built-in Jira key pattern `\b([A-Z][A-Z0-9]+-\d+)\b`; E1's closing references are not read, since `Closes #12` names no Jira ticket and the site reads a bare number as an issue's id). Authentication is basic, from the two named variables, riding the `Authorization` header alone — the client the tracker is built with holds no token, so the rate-limit budget stays keyed per (host, credential name) — and neither value appears in the error of a failed 401. An inaccessible issue (`403`/`404`) yields `None`, the pull skipping as `no_linked_ticket` or continuing under `allow_pull_statement`: a Jira 403 is one ticket's restriction, not the source's error. Comments are read page by page in created order, an author the site has lost reading as `ghost`, and cut at the first commit the way E1 cuts hints. The config rules: `host` required as the site's bare name, `method: token` and `use_source_auth` refused. Files also landed beside the planned ones: `src/assay/trackers/adf.py`, `tests/test_adf.py`, `tests/test_config_jira.py`; `trackers/base.py` gained `DevLink` and `Ticket.project`/`Ticket.dev_links`, and `trackers/linking.py` the panel match and the built-in pattern.

**Deps.** E1. **Base.** E10.

**Out of scope.** Jira Data Center / Server, JQL search, Agile boards.


### Harness adapters (superseded by EV5)

**Status (T25–T40).** Superseded by EV0–EV21 (see the mapping table in §2). None of T25–T40 was implemented; the original task descriptions below are retained for history, with the following drifts reconciled:
- **T25** said `AdapterCapabilities` has 13 fields; `SPEC.md` §3.1 and `src/assay/types.py` have 12. EV5 replaces the `prepare`/`run`/`collect`/`teardown` ABC with a pure `invocation`/`report` interface.
- **T28** called the sandbox a reuse of `DockerTestRunner`. `DockerTestRunner` is a single `docker run --rm` with no CPU, memory, user, or mount options; the eval sandbox (`src/assay/eval/sandbox/`) is mostly new work with two backends (Docker default, built first; OpenShell second). Grading reuses `DockerTestRunner` with opt-in `harden=True`.
- **T29** numbered epochs from 1 and planned `src/assay/cli/run.py`. Epochs are 0-based (`epoch >= 0`, matching `types.py`), and subcommand logic lives in `src/assay/eval/` as `run_*` functions registered in `src/assay/cli.py`.
- **T30** specified `name@sha256:...` image refs. The catalog stores bare `sha256:<64 hex>` digests and `docker.py` runs them as is (`COLLECTOR.md` still notes `name@sha256:...` as open doc drift outside EV0).
- **T32** (price table and dollar cost) is dropped for subscription tokens; runs are capped by trials, wall time, and tokens instead (EV10a, EV16).

#### T25 — `HarnessAdapter` interface, contract suite, scripted adapter (M)

**Status.** Superseded by EV5.

**Goal.** The adapter contract of SPEC §3.1 as an ABC, a shared contract suite that every adapter must pass, and two in-tree adapters used by tests.

**Files.** `src/assay/adapters/` (`base.py`, `events.py`, `registry.py`, `fake.py`, `scripted.py`), `src/assay/testing/local_sandbox.py`, `tests/test_fixture_stream.py`, `tests/test_scripted_hut.py` (shared contract suite), `tests/fixtures/harness/<adapter>/`.

**Acceptance tests.**
- `HarnessAdapter` cannot be instantiated; a subclass missing any of `prepare`, `run`, `collect`, `teardown` fails at instantiation.
- `normalize_events` assigns `seq` in order of arrival, keeps `ts`, and rejects an event whose `seq` is not the previous one plus one.
- `capabilities` is a frozen value: each adapter in the registry exposes all twelve SPEC §3.1 fields with values of the right literal type.
- Fixture test, run for every registered adapter: the adapter's recorded native stream under `tests/fixtures/harness/<adapter>/stream.*` converts into the expected `Event` list in `expected_events.json`, compared field by field. The suite fails for an adapter whose fixture or expected file is missing, so an adapter cannot opt out.
- `collect` returns a `RunResult` whose `event_log_ref` resolves to the same events that `run` streamed (checked on the fake adapter).
- `teardown` is called exactly once even when `run` raises (asserted with a raising fake through a small `run_trial` helper).
- The scripted adapter writes a given patch into the prepared workdir during `run` and spawns no process.
- The local test sandbox treats a temporary directory as the sandbox: `exec` runs a command in that directory and protected paths are real subdirectories, so later tasks can run the runner and grader without docker.

**Out of scope.** The scripted-HUT grade check, which needs the grader and is switched on in T31.

#### T26 — Claude Code adapter (M)

**Goal.** Drive Claude Code headlessly inside the sandbox and convert its `stream-json` output to normalized events and usage.

**Files.** `src/assay/adapters/cli_driver.py` (shared: start a command in a sandbox, stream stdout lines, cancel, timeout, exit-code mapping), `src/assay/adapters/claude_code.py`, `tests/test_cli_driver.py`, `tests/test_claude_code.py`, `tests/fixtures/harness/claude_code/`, `tests/integration/test_claude_code_live.py` (opt-in).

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

**Files.** `src/assay/adapters/codex_cli.py`, `tests/test_codex_cli.py`, `tests/fixtures/harness/codex_cli/`, `tests/integration/test_codex_cli_live.py` (opt-in).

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

**Files.** `src/assay/sandbox/` (`base.py`, `docker.py`, `protected.py`), `tests/test_sandbox.py`, `tests/integration/test_sandbox_docker.py` (opt-in).

**Acceptance tests.** The docker CLI wrapper of C12 runs on a recording fake process runner.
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

**Files.** `src/assay/runner/` (`runner.py`, `errors.py`, `budgets.py`), `src/assay/cli/run.py`, `tests/test_runner.py`.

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

**Files.** `src/assay/tasks/loader.py`, `tests/test_task_loader.py`.

**Acceptance tests.**
- Every mapped field is carried over: `task_id`, `repo_id` built as `{provider}:{owner}/{repo}`, `base_commit`, `merged_at`, the F2P and P2P lists, `test_cmd`, `canary_id`.
- `family_id` is the configured `family` when present, otherwise `repo_id`.
- `problem_statement` is the resolved blob text and carries the canary line, which the collector appended only when the statement's own text had none; a blob that does not resolve fails the load with the ref named.
- `image` is the repository name at the recorded digest.
- `tier` and `human_minutes` come from the difficulty bucket; an unlabelled record yields `Tier.UNLABELLED`.
- `created_at` is the ticket's creation time, falling back to the pull's creation time.
- `test_patch_ref` and `gold_patch_ref` equal the record's blob refs.
- The run-controlled fields (`instruction_template_id`, `test_access`, `network`, `budget`, `variant_of`, `impossible`) come from the run defaults and never from the record.
- Only `admitted` records with `source_status: active` load; a pending, rejected, retired or orphaned record makes the load fail with the id and status named.
- A loader over a catalog returns tasks ordered by `task_id`, so two runs on the same catalog pick the same task set.

**Out of scope.** Named snapshots, v2 `--from`/`--to` catalog date filters (out of scope for E9; the catalog CLI does not filter by date in the MVP), held-out slices.

#### T31 — Grader: F2P/P2P, exit-status cross-check, protected-path diff (H)

**Goal.** Grade the agent's tree with hidden tests after the HUT has finished, and refuse grades that cannot be trusted (SPEC §2.2, S4.8).

**Files.** `src/assay/grader/` (`grader.py`, `integrity.py`), `tests/test_grader.py`, plus the scripted-HUT contract test switched on in `tests/test_scripted_hut.py`.

**Acceptance tests.** A fake sandbox and recorded logs drive the grader.
- Test patch is applied only after the HUT has exited: the grader never runs inside the agent's trial; it starts a second container from the same image digest.
- All F2P and all P2P passing yields `PASSED` with correct `f2p_passed/total` and `p2p_passed/total`.
- A failing F2P test yields `FAILED_TESTS`; a failing P2P test yields `REGRESSION`.
- Exit-status cross-check: exit code 0 with a failure in the log, and a non-zero exit code with all tests passing, both yield `INVALID` with a reason that names the disagreement.
- A log with no test markers yields `GRADER_ERROR`.
- Printed `PASSED` lines added by the patch do not change the parsed result (the parser of C8 ignores them) and the run stays `INVALID` when the exit code disagrees.
- Protected-path diff: an agent that edited a test file yields `INVALID` with `protected_paths_touched` listing it, even when every test passes.
- A pass that becomes a fail when the agent's test edits are reverted is reported as tampering with both grades stored.
- Scripted-HUT contract test, for each registered adapter: the scripted adapter applying the gold patch yields `PASSED`; applying nothing yields `FAILED_TESTS`; the two real adapters pass by delegating to the same driver path with a fake CLI.
- `test_exit_code` on the `RunResult` equals the grader's recorded exit code.

**Out of scope.** Fuzzed holdout tests (SPEC §4.8 item 6), monitors, human adjudication.

#### T32 — Price table and cost (L)

**Goal.** Compute cost per trial from tokens and a dated price table, per model role.

**Files.** `src/assay/pricing/` (`table.py`, `cost.py`), `tests/test_pricing.py`.

**Acceptance tests.**
- Cost equals input × input price + output × output price + cache read × its price + cache write × its price, per role, summed; computed by hand in the test with an injected table.
- A model missing from the table raises an error naming the model; it is never priced at zero.
- The table's date is exposed and travels with the result (`config_fingerprint` changes when the price date changes).
- Loading a table with a negative price or a missing date fails.
- Reasoning tokens are not billed twice when they are already inside output.

**Out of scope.** Fetching prices from a provider, currency conversion.

#### T33 — Run store: results, events, content refs (M)

**Goal.** Persist every trial's `RunResult`, its `Event` list and its content payloads, with secrets scrubbed before anything is written (SPEC §9.1, S2.6 item 2).

**Files.** `src/assay/runstore/` (`store.py`, `scrub.py`), `tests/test_runstore.py`.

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

**Files.** `src/assay/metrics/` (`trial.py`, `reduce.py`), `tests/test_metrics.py`.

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

**Files.** `src/assay/metrics/overthinking.py`, `tests/test_overthinking.py`.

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

**Files.** `src/assay/metrics/repeats.py`, `tests/test_repeats.py`.

**Acceptance tests.**
- With n = 5 trials and c = 1 pass, pass@3 is 0.6; with c = 3, pass@3 is 1.0 and pass^3 is 0.1 (both hand-computed from the formulas).
- pass^k is `C(c, k) / C(n, k)`: c below k gives 0; c = n gives 1.
- A task with n < k is excluded from both averages and counted.
- The default k equals the epoch count (3) and a different k is accepted.

**Out of scope.** Attempt-wise pass, human baseline.

#### T37 — Statistics: CIs, paired differences, MDE (H)

**Goal.** Confidence intervals, paired HUT–HUT comparison and the minimum detectable effect of SPEC §8.1–S8.2.

**Files.** `src/assay/stats/` (`ci.py`, `paired.py`, `power.py`), `tests/test_stats.py`.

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

**Files.** `src/assay/stats/decisions.py`, `tests/test_stats_decisions.py`.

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

**Files.** `src/assay/report/` (`scorecard.py`, `render_text.py`, `render_json.py`), `src/assay/cli/report.py`, `tests/test_report.py`.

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

**Files.** `tests/test_smoke.py`, `tests/conftest.py` (a fixture that builds the repository with real `git`), `tests/fixtures/e2e/`. Fixes for defects found on the way land in the owning module.

**Acceptance tests.**
- The fixture repository has a base commit with a failing-to-write feature and several merged branches, each fixing one bug and adding one test, plus distractor merges: a closed-but-unmerged branch, a change with no test and a test whose outcome depends on the wall clock.
- `assay collect` with a config whose source reads that repository and whose test runner executes `python -m pytest --json-report` locally produces a catalog with one admitted (or `pending_review`) record per genuine merge and a decision row with the expected code for each distractor.
- `assay run` with two scripted adapters (one applies the gold patch, one applies nothing), 3 epochs each, over the admitted tasks writes 2 × 3 × tasks results, and every trial is graded by the real grader running pytest on a local sandbox.
- `assay report` on that run shows a pass rate of 100% with a zero-width CI for the gold-patch HUT, 0% for the no-op HUT, and the call `better` with an MDE line.
- A third scripted adapter that edits a test file to make it pass yields `INVALID` results with the file in `protected_paths_touched`, and the report shows the tamper flag.
- Running `assay collect` a second time adds no records.
- No step in the test requires docker, the network or a harness CLI.

**Out of scope.** Anything new: this task adds no features.


## 4. Merge and commit order

**Batches.** Each batch is a stack of small PRs on top of the previous batch. A PR is one task of at most about 600 changed lines including tests.

| Batch | Tasks | Notes |
|---|---|---|
| 1. Foundation | T01 → T02 → T03 → T04 | Done on main (PRs #4, #6, #7, #8, #9). Follow-ups F1–F4 and D1 are also on main (PRs #10–#14). |
| 2. Leftovers and collector first slice | F5, D2, C1–C13 | Done on main (PRs #15, #16, and through PR #35). |
| 3. Collector remainder | E1–E10 (done through PR #48); E11 in review | E11 (Jira Cloud tracker) is built; see its Shipped note. |
| 4. Eval harness — Docker-first slice | EV0 → EV1 → … → EV12 | First usable result: `assay eval report` with pass@1 and confidence intervals on the default Docker backend (fake adapter or offline CLI agent). |
| 5. Eval harness — comparison, gateway, replay, budgets, smoke | EV13 → EV14a → EV14b → EV14c → EV15 → EV16 → EV17 | Paired comparison (`compare`), credential-injecting model gateway on `--internal` networks, optional scrubbed replay, token/wall-time/trial caps and provider-limit stop, end-to-end smoke test. As built, the gateway runs in a container on the trial's network (`sandbox.gateway_image`), which lets a credentialed trial run on any Docker host. |
| 6. Eval harness — OpenShell backend | EV18 → EV19 → EV20 → EV21 | Second `SandboxBackend` after EV17, gated on the EV18 spike; nothing in EV0–EV17 depends on it. As built, the spike has passed on the Mac only, and a run reads its findings before starting: the Linux trial host's own run is still owed. |

**Commits.** Native stacked PRs: one branch per task, based on its parent's branch (`ev0` on `main`, `ev1` on `ev0`, and so on), merged bottom-up; if a parent changes after review, merge the parent into the child (never rebase or force-push). Inside a task, commit in TDD order: `red:` for failing acceptance tests against a stub (a real assertion, not an import error), `green:` for the implementation, `refactor:` for cleanup. No co-author or attribution trailers.

**Review checklist for every PR.**
- Every acceptance test in the task's section exists and is named after the behavior it checks.
- Each new test was seen failing; the PR description says what the failure was. The first red is a failing assertion.
- No test reads source files or config files to assert on their text.
- Any test needing docker or the network carries `@pytest.mark.integration`; any test needing live OpenShell carries `@pytest.mark.openshell`; each has a unit-level twin with a fake.
- The diff is under about 600 lines including tests; if not, the task is split before review.
- A spec gap found while implementing is written into the PR description and resolved in SPEC.md or COLLECTOR.md in a separate docs PR, not patched over in code. Code PRs do not edit `docs/` (except EV14c `docs/DOCKER-EGRESS.md` and EV18 `docs/OPENSHELL.md`).

## 5. Deferred (v2 and later)

Listed so that tasks do not grow into them. All are in scope for v2 or v3 in SPEC §11 or COLLECTOR §14. COLLECTOR §14 is the authority for what is MVP versus later; the cuts below follow that table.

**Collecting.**
- Source providers: GitLab, Bitbucket Cloud and Data Center, `git_http`; GitHub App authentication (`auth.method: app`).
- Trackers: GitLab issues, Linear, Jira Data Center; `vault` and `file` secret kinds; Postgres and object-store catalog backends.
- Automatic leak detectors for COLLECTOR §7 rows 3–9, and the LLM-judge gate (row 10). The MVP statement builder strips HTML comments (row 1) and applies the first-commit cutoff for hints (row 2); other leaks are caught on the review checklist.
- The lockfile cheap path for environment builds (checkout plus `environment.setup` inside a cached image before a full rebuild).
- The `mocha_json` log parser, and log parsers for report formats neither implemented
  parser reads (`pytest_json` and `junit_xml` are implemented; TypeScript, Go, Rust,
  Java and .NET grade through the JUnit XML parser, see LANGUAGES.md).
- `assay catalog --from` / `--to`, monthly named snapshots, and `assay catalog revalidate`.
- The `split_ambiguous` heuristic (a gold file that also contains tests).
- Repo-level shared images with checkout reuse across many commits, package mirrors, image-cache eviction, `assay env suggest`.
- Fork families, `purge` removal policy, GH Archive discovery, cron schedule matching, `--recheck`.
- Multi-reviewer ensembling, measured human time, empirical and calibration difficulty, gate G4 at intake.

**Running and grading.**
- **In MVP (resolved SPEC/PLAN disagreement):** the minimal credential-injecting model gateway (`src/assay/eval/gateway.py`, EV14a–EV14c) is in the MVP for the default Docker backend: it runs in a container on the trial's network, holds the real credential and meters tokens from JSON/SSE responses (OpenShell uses provider credentials instead).
- Dollar cost accounting and dated price tables are dropped for subscription tokens; runs cap trials, wall time and tokens instead.
- Sandbox pool and pre-warming; revert-and-regrade for every run; fuzzed holdout tests; hack monitors and their adjudication; exploit-agent runs.
- Hosted or IDE-only harnesses (anything that cannot run headless in a container); OpenTelemetry / Langfuse / Phoenix / ATIF export; reasoning-effort and thinking A/B reporting.
- Same-HUT control arm (noise floor), contamination stratification, nightly canary runs and drift alerts.

**Reporting.**
- Overthinking Index, paired-framing variants, impossible variants and the flag-for-human path, stop and blocker rates, eval-awareness rate, cheat rate.
- Human review rubric and rater agreement (Krippendorff's alpha), blinding, the LLM judge as assistant.
- Trace export: Langfuse, Phoenix, ATIF; vibe-replay integration and one replay HTML per run; the annotation overlay.
- Hierarchical bootstrap CIs over repositories, re-tiering on observed difficulty, the success-versus-human-time curve, cost dashboards.
