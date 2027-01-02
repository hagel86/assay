# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- A source can track its pulls' tickets in Jira Cloud beside GitHub issues.
  `issue_tracker: {type: jira, host: yourcompany.atlassian.net, ...}` reads one Cloud
  site over REST v3 (`https://{host}/rest/api/3`); the auth is `method: basic` from
  the two environment variables the block names — `username_env` and `token_env` —
  whose values ride the requests' `Authorization` header alone and never a URL, an
  error or a log, or nothing at all for a public project (`auth` absent or
  `method: none`); `method: token` and `use_source_auth` are refused, the host's
  bearer token must not leave its host. One `GET /myself` per source per run proves
  the site and the credential before any candidate links; refused, the source aborts
  with nothing written. The ticket is the issue endpoint's key, summary, description
  (an Atlassian Document Format document, converted to plain text), status name,
  created time and project key, and the development panel's pull requests; a panel
  pull that is the candidate's pull in the candidate's repository makes the link
  source `dev_panel`, and a panel that cannot be read decides nothing. The comments
  are read page by page in created order, an author the site has lost reading as
  `ghost`, and cut at the pull's first commit the way GitHub issues' hints are. A
  ticket the site refuses — 403 or 404 — skips the pull as `no_linked_ticket` instead
  of aborting the source, which is where jira differs from `github_issues`: a Jira 403
  is one ticket's restriction, and a 401 aborts as everywhere. The linking step is the
  shared one without its closing references — `Closes #12` is GitHub's spelling and
  names no Jira ticket — falling back to the built-in Jira key pattern
  (`\b([A-Z][A-Z0-9]+-\d+)\b`) when neither the tracker nor the source names patterns.
- A sandbox backend can be asked what a command changed in a trial's work tree, and a copy of the
  tree can leave paths out. `SetupSandbox` (`assay.eval.sandbox.setup`) is `SandboxBackend` with
  two operations: `setup` runs a command in the trial's sandbox before the agent's and answers
  with how the run ended and the outermost paths the command created, changed or removed under
  `/work`, and `copy_out` takes `exclude`, paths from the tree's root that are not copied with
  all that is under them. The Docker backend runs the command in a container of the sandbox's
  own, on no network and holding no placeholder, and reads what changed off the tree the
  container mounts; the OpenShell backend runs it under the sandbox's own policy and lists the
  tree before the command and once it has ended, since the tree is the sandbox's own, and
  leaves the named paths out of the archive by moving them under a holding of the tree's own,
  which goes with the copy.
  `assay.eval.sandbox.changes` holds what the two agree on: a tree described by its files
  (whether their owner may run them, their size and a digest), its links and its directories;
  the paths two descriptions disagree on; the outermost of them; and `as_before`, which puts a
  tree back as the base holds it under named paths, so that the patch made of it against the
  base shows the base's version of those paths and the agent's work elsewhere. What is left
  out is left out by path: the agent's changes under a path the command changed are not in the
  patch, and a file the command made that the agent copied or moved elsewhere is in it under
  its new name. `assay.testing.fake_setup.FakeSetupBackend` is the fake backend with the two
  operations. No trial ran a setup command before the next entry.
- A trial runs its task's setup command before the agent, so that the agent can run the
  repository's own tests instead of fixing code blind. An eval config names a command for a
  task source (`setup.sources.<source id>`: `command`, a list of words run as written, and
  `timeout`, ten minutes where none is written), by source so that repositories differ; a
  source it names none for has its trials run as they always did, call for call. On each fresh
  copy of the base tree, before any sandbox of the agent's is made, the command runs there at
  the base commit with no network and no credential: `SetupSandbox` has a third operation,
  `prepare`, which makes a sandbox from the spec's image, limits and work tree alone, runs the
  command and takes the sandbox away, whatever came of it. The Docker backend runs it in a
  container given no network, with no gateway made for it; the OpenShell backend, where the
  tree is the sandbox's own, makes a sandbox with no provider under a policy with no network in
  it, and the tree that sandbox hands back stands on the host in place of the one sent, within
  the bound `sandbox.max_tree_mb` gives a tree's archive. The command's sandbox is given each
  credential the config names by its variable alone, empty, over anything the image bakes in
  under its name. A setup command asked of a sandbox that has a provider is refused there and
  nothing runs. The agent's sandbox is then made of the
  tree as the command left it. The tree taken back from it leaves out what the command changed
  and the base is put back under those paths before the patch is made of it, so the patch is
  the agent's alone: it sets no `tests_modified`, trips no protected glob, and a generated tree
  of any size is nothing to its size. The prompt is the same with a command as without, and the
  test patch is applied where it always was. How long the command took and what it changed are
  kept with the trial in a table of their own (`eval_trial_setup`, migration 0016), apart from
  the agent's wall time and tokens; a trial recorded before has none, and nothing is said of
  any setup. A command that exits non-zero, is cut off or cannot run ends the trial as an infra
  error by `setup_failed`, with what came of it and the end of what it said in the agent log,
  scrubbed, and the agent's command never runs; a resume runs the trial again. A run whose
  backend cannot run the command is refused before any trial. A command named for a source no
  selected task is from is said of on stderr, for no trial runs it. What is left out is left
  out by path, and by nothing else: the agent's changes under a path the command changed are
  not in the patch, so a setup command is to change no path the agent has work under. Where
  the tree is taken back as it lies, as on the Docker backend, a link the agent leaves above a
  path the command changed makes the trial `INVALID` for the link, as a link in its tree does
  where no command ran; where the agent has put a file where a directory above such a path
  stood, that path is passed over and the tree is graded as the agent left it. On the
  OpenShell backend the tree the command leaves is handed back through the filter that refuses
  a link, as the agent's own tree is: a command that ran and left one, as a virtual environment
  does, ends the trial by `setup_failed`, saying that the command ran and its tree could not
  be brought back. The same is said, with the command's time and what it said, where the tree
  it left cannot be read to say what it changed. The copy is opened again where the command, or the
  agent's sandbox over it, left a directory of it closed to its owner — after the command, whether
  it ended well or not, and once the agent's sandbox is gone — so that the trial's directory is
  taken away as any other's is and a resume, which gives the trial that directory again, copies the
  base into it and runs the command a second time; a directory a run before left closed is opened
  again where the copy is made over it. The `setup` block stands in a config's canonical form only
  where it names a command, so a config that names none keeps its hash, and a run made without a
  setup command is resumed under the config it was made with.
- A pull whose gold patch holds a test or a doctest is flagged `split_ambiguous` and sent to the
  review queue instead of being admitted unseen. The split of a pull's diff is unchanged — no
  file moves between the patches and the patches' bytes are what they were — but the collector
  now reads the added lines of each gold-side file for the ways a test is written in any
  language, nothing keyed on the file's extension or on one ecosystem's parser: a doctest
  prompt (a line that stripped starts with `>>> `), a test declared by name (`test_…`, `testX…`,
  `TestX…` followed by `(`, or a bare `test(`/`describe(` opening a statement), and a test
  attribute, annotation or macro alone on its line, the token read exactly as written (`@Test`,
  `@test`, `#[test]`, `#[cfg(test)]`, `[Fact]`, `[Theory]`, `[Test]`, `[TestMethod]`) with
  `@pytest.` matching whatever follows the dot, and the C and C++ `TEST(`, `TEST_F(`, `TEST_P(`
  at the start of a line). Lines a `#` comment opens or a triple-quoted string holds are not
  read for the names — a doctest prompt and a test attribute are, the first because a doctest
  lives in a docstring — and only added lines count: a removed or context line never flags. The record stores the flagged paths (`inline_tests`, sorted); such a record
  is never auto-admitted whatever `review.mode` says, the journal counts it in the `review`
  bucket, the queue rates it severity 1, `assay review show` and `assay catalog show` name the
  paths, and the review app's item page lists them beside the gates with what to check. The
  read is on for every source and no config key switches it off; a flagged pull is never
  rejected and nothing is moved between the patches.
- A run records, when it is made, what its trials ran as their setup: `eval_runs.setup_hash`,
  a hash of each setup command with its time, by source, over the sources the run's tasks are
  from, or `none` where no task of the run is from a source the config names a command for
  (migration 0017). `assay eval compare` ranks two arms together only where their runs' setup
  is the same: a pair whose runs differ is reported as unmatched, naming setup with what each
  run holds, as it names a differing task-set or prompt hash. A run recorded before the column
  existed reads unrecorded, with none invented for it, and pairs with one that recorded `none`
  only where no trial of it kept a setup command, since none ran one; where one did, a command
  ran whose hash is not known, and it pairs with no run. A pair kept apart by its setup
  alone is said to have run under different setups — or, where a run of it ran a command
  whose hash is not known, not to have run under setups known to be the same — and never
  to have run other tasks or other prompts. A resume keeps what the run stored.
  `assay eval report` says the setup a run recorded or that none is recorded, and for each arm
  how long its setup commands took together and over how many trials, and the paths they left
  out of the patch. The compare page and the trends page read the rule the same way: with one
  arm chosen, an arm of a run under another setup is held back and says so, as is the arm of
  a run whose setup command is not recorded; chosen all the
  same, arms of runs under another setup are of two cohorts and only one is charted, under a
  header that says its setup; and on the trends a point under another setup is joined to no
  line and names the change. Runs made before a setup command existed were run with the agent
  unable to run the repository's own tests, and are not comparable with runs that name a setup
  command.
- A collector builds a source's recipe image once and reuses it while it stands. The image
  cache lives under the catalog root, an `images/` directory beside `blobs/` and the journals'
  `state/`: one JSON entry per image, a file per key, written through a temporary file and
  renamed, a torn or unreadable entry read as absent — no SQLite table and no migration. A
  recipe's image is cached under a key of the source's id, the recipe's content digest and the
  staged context's digest — every file the build can copy, sorted by path with its mode and its
  content digest, the recipe's text included — so a changed recipe, a changed context file and
  a pruned image each build again, and a run whose recipe and context are unchanged runs no
  `docker build`; one line on stderr says whether a source's image was reused or built, and
  the journal records an image reused, built, overlaid and rebuilt. A source may name
  `environment.setup`, a command of words run as written once per candidate, before any
  validation run, in a container of the source's image created by digest with a copy of the
  candidate's commit tree mounted at `/work` — the install reads the dependency files the pull
  itself added, and writes into the copy, which is removed once the overlay has run — with the
  scrubbed child environment, no credential and the network the image's build had, under
  `environment.setup_timeout` (ten minutes by default). A
  container that exits 0 is committed without a tag — `docker commit` answers the image's
  own `sha256:` Id, pinned through the same check every image is pinned by, so the read-back
  depends on no name another overlay beside it could move — and that digest is what the
  candidate's validation runs in and its record pins — every admitted task still pins exactly
  one immutable image digest. The overlaid image is cached under the dependency lock digest at
  the candidate's own commit and under the image it was installed over
  (the lock files of npm, cargo, Maven, Gradle, .NET, Go and the common spellings of
  the rest, named by spelling only — no package manager is run or parsed — with
  `environment.lockfiles` adding whole-path globs), so two candidates whose commits hold one
  dependency set run the overlay once — sequential candidates do; two same-lock candidates
  in flight together each install, and the second to store wins the entry both can hit —
  and a pull that adds a dependency of its own gets it installed. A commit that names no lock
  file at all is cached nowhere, so no two such commits share an image.
  A non-zero exit, a timeout or a container that cannot start is the cheap path
  failing: a Dockerfile source's recipe image is rebuilt from its recipe and the overlay is
  tried once more; a second failure — or a first one on a source whose `environment.image` is
  prebuilt, which has no recipe to rebuild — rejects the candidate as `env_install`, with the
  scrubbed tail of the install (the last 40 lines and at most the last 4,096 characters) in
  the decision's detail. A record's environment carries the setup command and the lock digest,
  and `assay catalog show` prints them with the environment. The three keys are left out of a
  config's digest (`compare=False`), so a config that names none of them hashes as it did
  before they existed, no stored digest moves, and a run made before this version is resumed
  under the config it was made with.
- A collector can freeze what a source installed and build behind an internal mirror. A
  source may name `environment.freeze`, a command of words run as written after the setup
  ended well — or, where the source names a freeze and no setup, once per recipe image over
  an empty directory assay makes (its name begins `assay-freeze-`), there being no candidate
  tree at build time — in a container of the image the dependencies live in, under the same
  box. What it prints, read as UTF-8 and neither empty nor over five mebibytes, is stored once as
  a catalog blob: the reference lands in the image cache entry and in every record admitted
  under that image, and `assay catalog show` names the blob among the others and prints its
  text with `--frozen-lock` (`none` where none is kept). A freeze that fails, prints nothing usable
  or prints too much is said on stderr and the environment is recorded without a frozen
  lock — the freeze is a record of what was installed, not a gate. A source may also name
  `environment.mirror_prefix`, an internal `http` or `https` prefix with a host, no
  userinfo, query, fragment, whitespace or control character, ending in `/`: the build gets
  it as `--build-arg ASSAY_MIRROR=<prefix>` (a recipe that wants it says `ARG ASSAY_MIRROR`
  and its own default; one that does not ignores it, and no other build argument is ever
  passed), and the setup and freeze words may fill it as `{mirror}` — a `{mirror}` under no
  mirror is refused when the config loads, naming the key, as a `{credential}` in these
  words is refused too. The mirror is part of the recipe image's cache key and of the overlaid entry's key beside it, a build made
  with another mirror being another image. Both keys are left out of a config's digest
  (`compare=False`), so a config that names neither hashes as it did before they existed.
- An arm names its own MCP servers, hooks and extra arguments, in a `tools` block under the arm
  (`mcp_servers`, `hooks`, `args`), so that two arms which share a harness and a model can differ
  in these alone. The config describes a server as any harness takes it — run by a command of its
  own, with an environment, or reached at an http or https address, with headers; one of an arm's
  servers is one or the other, and no two are named alike — and a hook by the event it runs at, the
  tool it matches and its command. Nothing in the core of assay names one harness's flag or one MCP
  product: `HarnessAdapter.given_tools` is what an invocation is given for an arm's tools, and a
  harness's adapter translates. The `cli` adapter, and each built on it, gives the extra arguments
  to its command as they are written. The `claude_code` adapter gives Claude Code its servers in a
  config file written among the trial's inputs and named with `--mcp-config`, with
  `--strict-mcp-config` so that no server is loaded but the arm's, and its hooks in a settings file
  named with `--settings`. Those files are written before any sandbox is made, so a server's
  command, environment, address and headers, and a hook's command and matcher name neither
  `{credential}` nor `{base_url}`, which a sandbox gives after, nor a placeholder nothing fills; an
  argument may name them, being filled as the command is, whatever format spec or conversion
  follows it. A text in no form to read is refused as a harness's command's is, and a format spec
  nested past what the stack holds is refused at every level as a placeholder nothing fills. An
  address that holds a credential — a password in its user information, behind a colon written or
  percent-encoded, or a user's name, a value of its query or a word bare in it that looks like one,
  its parts cut by `&` or by `;` and each read as its percent-encoding decodes — is refused, and so
  is one in no form to read. A refusal says a placeholder's name or a server's as written only
  where it is a plain name and no credential, and each part of a problem's path where a key stands
  the same: anything else is said as `str`, so that a token pasted where a name or a key belongs is
  printed by nothing. An adapter that knows no way to pass servers or hooks refuses them naming its
  harness, as the generic `cli` adapter does, and one that gives a command no extra arguments
  refuses them: a run with such an arm is refused before any trial. A server reached at an address
  is reached only where the sandbox can reach it: on the Docker backend a trial has no network, but
  the gateway in front of its credential's hosts where it has one, so a server at another address
  is not reached. An arm's tools are in its fingerprint, so that two arms which differ in them are
  two configurations and do not read as one, and are kept with the run when it is made
  (`eval_arm_tools`, migration 0018): `assay eval report` says for each arm the names of its
  servers and how many hooks and arguments it named, says `none` where the arm named none, and says
  of an arm recorded before that none is recorded. An arm that names no tools, and a config whose
  arms name none, run and hash as they did.
- A generic `cli` harness says how its command takes an MCP config file, and so takes an arm's
  servers: `mcp_args` under the harness is the list of words, with `{mcp_config}` where the file's
  path goes — `mcp_args: ["--mcp-config", "{mcp_config}", "--strict-mcp-config"]` — said once and
  as a word of its own, and read as the command's own words are read: a placeholder nothing fills
  is refused with its word's place in the list, and so are `{credential}` and `{base_url}`, which
  a sandbox gives after the trial's inputs are written. An arm that names servers on such a
  harness is given one file among the trial's inputs, `assay-mcp.json`, in the shape most
  harnesses read — one object under `mcpServers`, each server `{"command": ..., "args": [...],
  "env": {...}}` or `{"url": ..., "headers": {...}}`, its texts rendered as the command's are —
  and the words are added to the command with the file's path in the place of `{mcp_config}`,
  after the arm's arguments. The words are read by the `cli` adapter and those built on it; a
  harness that names them for an adapter that writes no servers' file of its own is refused
  before the run starts, naming the harness. An arm that names no server is given no file and
  no word, whatever
  the words say. Hooks have no generic shape and are refused on a `cli` harness whatever it
  names, as are servers on a harness that names no words: the refusal says that `mcp_args` under
  the harness is how a harness declares it. The words take part in the arm's fingerprint the way
  the command does, and a config that names none loads, plans and hashes as it did.
  `HarnessAdapter.refused_tools` is asked of an arm's tools now, and says why *these* cannot be
  given; the default refuses either, as it did.
- The trends page leaves a point whose arm is unreliable — the share of its finished trials
  that were excluded over the reliability limit — out of its timeline: no point is drawn for
  it and no line joins the points on either side of it, so a run hurt by a setup failure no
  longer bends the line of its series. `?unreliable=1` draws the points, hollow and joined as
  every such point was drawn. Every point keeps its row in the table: one the timeline leaves
  out is greyed, and its marks say "not drawn". A note under the timeline's heading says how
  many unreliable points are left out and links to the page that draws them; asked for, it
  says how many are drawn hollow and links to the page that leaves them out — and where there
  are more series than a timeline draws, so that no chart stands, it says only that they are
  not left out. A point whose run is not finished is not left out for that alone: it is drawn
  hollow and joined as it was, unless the trials the run has finished make its arm unreliable,
  and then it is left out as any unreliable point is.
- A run that is broken or replaced is set aside, not deleted: `assay eval supersede RUN_ID
  --config FILE --reason TEXT [--by RUN_ID]` writes the mark — when it was made, which run
  replaces it where one is named, and why, one column each (`eval_runs.superseded_at`,
  `superseded_by`, `supersede_reason`, migration 0019) — and prints one line saying so;
  `--json` prints the mark's four keys. The reason is scrubbed of the config's resolved
  credential values, as a reviewer's free text is, and is refused unless it is one line of at
  most 500 characters that can be stored. An unknown run, a run that is still running, a run
  named as its own replacement and an unknown replacement are each refused at exit 1 with
  nothing written, and a catalog that cannot be opened is exit 4. Marking a run again replaces
  the mark, and moves neither the run's status nor its `finished_at`: a finished run stays
  finished, and the mark says its results are not to be read. `assay eval compare` refuses an
  arm of a marked run, naming the run that replaces it, unless `--include-superseded` is given,
  and each comparison says per arm whether the run was marked; `/eval/trends` leaves marked
  runs out unless the query `superseded=1` asks for them and says how many are left out, and
  the compare picker offers their arms only then. `assay eval report` and `assay eval status`
  say the mark — the report in a banner at the top, and both under `"superseded"` in their JSON
  — and the review app greys a marked run in its list of runs under a `superseded` badge and
  the line "superseded by <run> on <date, UTC>: <reason>", its own page saying that line first.
  `assay eval run --resume RUN` refuses a marked run before any trial.
- Each option of the compare page's picker says when its run was made, in UTC to the minute,
  how the run stands — running, finished, interrupted or failed — and how many of the arm's
  own trials ended in an infra error and in a grader error, where any did: "night-2026-12-09:
  arm-a (m1) · 2026-12-10 21:00 UTC · running · 1 infra error". How an arm pairs with the one
  chosen is still said after that.
- A human baseline is a run of the store with one arm — the person's — so every report,
  comparison and page reads it with the code that exists: `assay eval baseline record --config
  FILE --file RESULTS.json --label TEXT [--by NAME]` and `assay eval baseline show --config
  FILE RUN_ID`.
  The results file is JSON of one shape — `{"results": [{"task_id": "...", "passed": true,
  "active_seconds": 3120}, ...]}` — one entry per task a person attempted: `passed` (the same
  grader passed the person's patch) is required and boolean, and `active_seconds`, the
  person's active time, is optional and a finite number of at least zero. An entry for a task
  the config does not select, a duplicate task, a missing or non-boolean `passed`, a negative,
  NaN or infinite time, a file that is not JSON of that shape and an empty file are refused at
  exit 1 with one line naming the first problem, and nothing is written. The baseline run is
  on the `human` backend (`eval_runs.baseline_json` holds its label, who recorded it,
  when and the counts; migration 0020 rebuilt `eval_runs` to admit the backend and keep the
  CHECK), and carries the config's own blob and hashes, so it pairs with the runs of the same
  cohort. A human arm pairs with an agent arm on the task-set hash alone — a person is given
  neither the prompt nor the setup, and the comparison says so in its note; two human arms, or
  a human arm against a run of another task set, are unmatched. `assay eval compare` stands the
  newest standing baseline of the same task set in the comparison with the arms named, unless
  `--no-baseline`. `assay eval report` prints a scorecard by suite — the whole task set and
  each tier — one cell per arm and one `Human` column where a baseline is named: the pass rate
  with its interval and n, the crash-adjusted pass rate, the regressions, the working time's
  median, the tokens and the cost the harness measured, and the tool calls; beside each arm's
  cell, its paired difference against the human on the tasks both hold with its interval and
  call — better, worse, tie, insufficient, unmatched — and the ratio of the arm's working time
  to the human's active time, NA where either is not measured; `--baseline RUN_ID` names the
  baseline, the default is the newest standing of the same task set, `--no-baseline` prints no Human
  column, and the JSON carries the same numbers. The review app badges a baseline in the list
  of runs, holds the scorecard on the run's page, offers the newest matching baseline's arm in
  the picker, says on the baseline's own page its label, who recorded it, when and the counts
  with the per-tier rates, and leaves the baselines out of the trends — a baseline is not a
  point in time of a harness — saying so and drawing them at `?baselines=1`.
  The baseline run is marked finished once its arm and its trials are written; a recording
  the process leaves before that is a run still going, which no report or comparison reads
  as a baseline. A reading takes a run for a baseline only where it is finished and holds
  the human arm: it passes such a run by where it stands unnamed, and refuses it, saying
  why, where it is named.
- A run records, when it is planned, the rule its per-trial token cap is counted by:
  `eval_runs.token_cap_rule`, the name of the rule — `cache_read_tenth`, where a token read from
  the provider's cache counts as a tenth of one. The cap has been counted by two rules — until
  PR #271 every token counted as one — and no run said which one it was planned under. A resume
  writes nothing over what the run stored, and a run recorded before the column existed reads
  none, which a page says as "rule not recorded (made before PR #271)": no rule is invented for
  it, whatever rule it ran under. A run's page says the rule the run recorded where it said the
  rule of the day of every run; it names a rule it knows no words of as that, and on the
  OpenShell backend, which counts no tokens, it still says the cap is not enforced. The rule is
  no field of the config: it stands in no blob and in no fingerprint, and moves no `config_hash`,
  `prompt_hash` or `task_set_hash`.
- Drift alerts: `assay eval drift` reads the groups of runs one fingerprint, task set
  and setup holds and measures each run against the run made before it — the pass rate
  under Holm, the broken share under Fisher's exact test, the share against the
  config's bound — and a run's report says its own alerts. A run is read by the stats
  settings its own config stored where those are ones a config may hold, and by the
  config at hand, with a note saying so, where the stored block holds a setting the
  parser would refuse. Stack: Based on #319.
- A harness's version is read off its bundle where the config gives none. `HarnessAdapter` takes
  an optional hook, `bundle_version`, which gives the version of the harness in a bundle or
  `None`; the default gives `None`, and the generic `cli` adapter keeps it. The `claude_code`
  adapter reads the `version` of the `package.json` at the bundle's root, as the npm package has
  it, cut of the space about it, in whichever of JSON's encodings the file is written; where
  there is no such file, where it is no regular file — a pipe in its place is not waited for —,
  where it is no JSON object or where it names no version or no text a page could show — a lone
  surrogate, a null character, a line break inside —, none is read, and nothing raises. A run
  asks for each arm, when it is planned, and records what it reads as the arm's
  `harness_version`; a `version` the config gives stands over it, and where nothing gives one ""
  is recorded as it was. An arm's fingerprint still hashes the configured version and none of
  the bundle's, so no fingerprint, `config_hash`, `prompt_hash` or `task_set_hash` moves. A hook
  that raises takes the run down before a run or an arm is recorded. The eval pages say "version
  unknown" for a harness recorded with no version, where they wrote its name with a space after
  it, and the trends page joins no line across a point whose version is unknown: into one,
  between two, and out of one the change is named and the series cut.
- The eval pages say of an arm how many of its trials the per-trial token cap cut off. A trial
  the cap stopped carries the flag `token_budget_exceeded`; one that had written a patch is
  graded all the same, so it can pass, and its tokens and its cost are what it had spent when
  the cap stopped it, so what its arm spent stands lower than an uncut run's would. A run's
  page says it beside the arm's tokens and beside its cost, where each was measured — "3 of 9
  cut off by the cap; totals are lower bounds" — and nothing beside not measured, where there
  is no total; the compare page says it in the Mark column of its table of arms, after
  "unreliable" where the report says so; and the trends page in the Marks of its row. The count
  is of an arm's finished trials, and an arm with none cut off says nothing of the cap. Grading
  and the pass counts are as they were. `assay.eval.metrics.cut_off` gives the count of an
  arm's trials and `cut_off_mark` the words every page says it in.
- A plan page in the review app, `/eval/plan`, says what the loaded eval config would run
  without running it: the tasks it selects, its epochs and the trials they plan, each cap of
  its budget, one row per arm, the smallest gap of pass rate the run could tell in points and
  the power of a five-point gap — under an assumption that a fifth of the tasks split between
  the arms, which the page names — and the command, naming the config by the path
  `--eval-config` was given. The eval runs page links to it. Beyond five hundred tasks the
  figures stand on five hundred and say so.
- A trends page in the review app, `/eval/trends`, shows a cohort's runs over the time they were
  made — the runs of one task set and one prompt template — read by model with a harness held
  fixed, or by harness with a model held fixed. One series per model or harness: a point per
  arm of a run at the run's time and its pass@1, the whisker of its interval through it, drawn
  as SVG by the server in a shape and a colour of its own, the eight there are, and a line from
  each point to the one before it, cut wherever the harness version, adapter, params, budget or
  epochs change. A point whose run is incomplete, or whose arm is unreliable, is hollow and
  never dropped; by harness each point is noted with its harness's version. Under the chart a
  table, "Pass rate over time", holds one row per point — when the run was made, the model, the
  harness and its version, a link to the run, the tasks the rate stands on, the rate, its
  interval, and what tells the point. Beyond eight series the table stands alone and says so.
  Where eval pages are served, the nav links the page as Trends, after Compare.
  The style sheet defines four more chart colours, `--chart-5` to `--chart-8`, and the rules a
  timeline's marks take.
- A run's page in the review app lists its trials by arm and by outcome — `?arm=` and
  `?outcome=` in its query, with a line over the table that says what it lists — and no more
  than two hundred at a time: past that it says how many it shows of how many, with a link to
  all of them that keeps the filters. In the arms table an arm's name is a link to its trials,
  and each outcome it counted a link to the trials that ended in it. A statement's ref is
  quoted as one path segment of the link to its text, whatever it holds.
- The review app's list of eval runs is headed Runs, and says of each run when it was made, in
  UTC to the minute; how many trials it holds; and, in a column of its own, how far they got.
  Each arm in it is a link to the comparison page with that arm chosen. With no run stored it
  says "No runs yet." A run's table of arms says how many tasks each arm dropped, marks an
  interval that is one point wide "(degenerate)", and says "not measured" where the report has
  nothing of an arm — no valid trial, no time, no tokens — and where no trial of it reported
  a cost, where it said "none" or "n/a"; the row of a trial whose harness reported no cost
  says the same in its cost cell. The column headings of that table wrap where the columns do
  not fit, so that in a window 1280 pixels wide every column of it is in view.
- The review app's nav names its links Review and, where eval pages are served, Evals and then
  Compare, which opens the comparison of arms; their addresses are as they were. The nav marks
  the page it is on with `aria-current="page"`, once per page and
  on no link of a page that refuses what was asked, so a screen reader says where you are.
  Every page, an error page too, opens with a skip link to its content that is out of sight
  until a keyboard reaches it, and its content is a landmark a keyboard can land on. A
  statement's text opens with a link to its item above its title, as an eval page opens with
  its crumb, and keeps the way back at its end.
  Every table has a caption that names it and sits in a region a keyboard enters, named by
  that caption. The statement editor's preview says what became of the asking in one status
  line of its own — `Preview updated.`, or the error where the app refused the draft — and
  the diff and the hints are no longer rewritten as an error's place. A notice a redirect
  lands on is a status region and a form's error an alert. The style sheet defines the
  colours a chart draws in, `--chart-1` to `--chart-4` and `--chart-grid`, for both themes.
- A run's page in the review app shows each arm's pass rate as a chart: a point at the rate on
  a scale of 0 to 100%, the whisker of its 95% interval through it, and the value written
  by it, drawn as SVG by the server with a table of the same numbers under it — tasks,
  rate, interval, valid, finished and planned trials, dropped tasks, and whether the arm is
  unreliable. A run whose arms' trials were all excluded, or all unfinished, lists its arms
  without drawing them. The chart is drawn wide and narrow, the window's width picks one, and
  each is one image to a screen reader, told by a description equal to the summary line under
  it, which names the arm with the highest pass rate, or each of the arms where they tie. A
  sample under ten tasks is said to be one.
- A compare page in the review app shows where two arms disagree, task by task. The pair is
  `a` and `b` in the query, and the first two arms chosen where neither is named. Its table,
  "Task diff: a against b", has six groups — where the second arm scores higher, where the
  first does, where both score 1.0, where both score 0.0, where they score alike between, and
  the tasks dropped from one side — each opened by its name and count; a task shows what each
  arm made of it, as passed over valid trials, and links to the trial of it the first arm
  ran. `assay.eval.metrics.task_flips` gives the six lists for any two arms; a pair whose
  runs do not join carries its reason and no tasks.
- A compare page in the review app is laid out around cohorts. It names the cohort it charts
  — the task set and the prompt template by the first eight characters of each hash, the tasks
  planned among its arms and its budget — and warns where the arms charted differ in budget,
  sandbox backend or assay version, naming each value and the first arm that has it. Under it
  each arm chosen has its pass rate on a chart and its row in a table with what its run's report
  says of it — rate, bootstrap and Wilson intervals, valid, finished and planned trials,
  dropped tasks — and, for the pair the task diff is of, its pass rate over the tasks valid in
  both. An arm chosen of another cohort is in the table as not charted and on no chart. Where a
  side of the pair dropped a task the chart says what its dots and the delta are over. The
  picker groups the arms by cohort, each group named by the first eight hex digits of its task
  set's hash and of its prompt's and by how many arms it holds, and says that adding arms
  changes adjusted p-values; the pairs table's p column says whether its values are raw or
  Holm-adjusted, and its last column, "Dropped a/b", says how many tasks each side dropped.
  With fewer than two arms chosen the page is the picker and the note that it needs two arms
  or more. In a narrow window the picker narrows inside its row, and the page does not scroll
  sideways. A run with a per-trial token cap brings the note that the rule a cap is counted by
  changed. `assay.eval.metrics.cohorts` gives the groups.
- The review app's queue shows its statuses as chips between its filters and its table: one
  per status and one for every status at once, each a link to the queue read by it that says
  how many items stand under it, the one read by marked current. An item's page holds the way
  on from it: a link to the next pending item — the first whose task id sorts after it, and
  where there is none, the first other pending item — or, where none is left, the words "No
  pending items."
- A compare page in the review app shows what each arm charted cost in agent time and in
  tokens. Its Time section holds a chart of two bars per arm — the mean agent time of the
  finished trials that hold one, and of those that passed, hatched — and a table with each
  mean, the trials it stands on beside the finished and the passed, and "no passing trials
  with a value" where that is so; the section says it counts the agent time of finished
  trials, excluded outcomes among them, and where a mean stands on fewer than ten trials.
  Its Tokens section holds the mean input and the mean output over the measured trials, each
  arm's count beside its finished trials and the state its run's report gives the counts; an
  arm with no counted trial says not measured and draws no bar, and where any arm that draws
  one stands on fewer than ten tasks the section says so. Each chart is titled by a heading
  of its own, right over it. `assay.eval.metrics.timed` and `assay.eval.metrics.tokens` give
  the numbers.
- A compare page shows what each arm charted cost, as its harness reported it in the log the
  run kept: a Cost section with a chart of two bars per arm — the mean cost per finished
  trial and per passing trial — and a table with each mean to four decimals and the trials it
  stands on beside the finished and the passed; the figures are the harness's own, at the
  model's list price, and an arm whose harness reported none says not measured. A Cost
  against pass rate section scatters each arm that has a cost and a pass rate by them, with a
  table of every arm's cost, rate and interval; it is not shown where the pair named is of
  two cohorts. Where a plotted arm's figures stand on fewer than ten tasks, each section says
  so. The cost section is the one place a compare page reads a trial's log, and only
  the finished trials of the arms charted. `assay.web.charts.scatter` draws the plot, and its
  round-number scale now reaches below one, for costs in cents.
- A compare page shows how many tools each arm charted's agent called per trial, counted off
  the transcripts its run kept: a Tool calls section with a chart of two bars per measured arm
  — its mean and its median over the finished trials that hold a count — and a table with
  each, how many trials hold a count beside how many were finished, how many finished trials
  hold no transcript or one that cannot be read, and whether a cut transcript makes the figures
  a lower bound, in which case each is written "≥". An arm is not measured, and says why, where its run kept the failed
  trials' transcripts only or none, or where its adapter emits no events; a trial with no
  transcript is never read as zero. Only the finished trials of the arms charted have their
  transcripts read, and where the pair named is of two cohorts the section does not stand.
  Where a plotted arm's figures stand on fewer than ten tasks, the section says so.
  `assay.eval.metrics.tool_calls`, `called` and `unmeasured_by` give the figures. A trial's page
  says its own as its last fact: the count, "≥" before it where its transcript was cut, or not
  measured and why; where the config its run stored cannot be read, the trial says that no
  transcript is stored for it.
- The `claude_code` harness adapter, which runs the command with `--output-format stream-json
  --verbose` and keeps what Claude Code printed as a transcript: what it said, each tool call
  with the tool's result, and how it ended. `assay eval replay` prints it and a trial's page
  shows it. A tool's input or output is kept up to 2,000 characters, and the transcript says
  when more was left out. The trial's token count is the line of result's, with what was
  written to and read from the cache taken into the input. A command that names another
  output format is refused. `adapter: cli` with `usage: anthropic_json` is as it was.
- The cost a harness reports for a trial, shown per trial and per arm. Claude Code's line of
  result carries `total_cost_usd`, what it estimates the trial spent at the model's list
  price; `assay eval report` now reads it from the log the run kept for each trial. A trial
  without one is left out of the sums. The text report has a `cost` line per arm and the
  JSON the fields `cost`, `total_cost_usd`, `mean_cost_usd`, `mean_cost_usd_passing` and
  `measured_cost_trials`. The run's page in `assay web` has a Cost column in its trials
  table, a cost cell per arm, and a note that the figure is the harness's estimate and not
  a bill. Assay computes no price of its own.
- `assay eval compare` and `/eval/compare` take arms of different runs. Two arms are ranked
  when their runs hold the same task-set and prompt-template hashes and ran under the same
  setup, a run that recorded no setup being as one that recorded `none` where no trial of
  it ran a command; a pair whose runs differ is unmatched, and the comparison names each
  field that differs with what each run holds. A
  mistyped id is refused with the runs and the arms there are, and with the run that holds an
  arm asked of the wrong one; one written some other way than `RUN:ARM`, with every arm there
  is. With one arm chosen, the compare page offers the arms of other
  runs that pair with it, each marked with how its run differs or that it does not.
- The eval pages of the review app show a trial's flags, which were stored and shown nowhere: a Flags column in a run's trials table, and on a trial's page each flag as a badge over a line that says what it means. The badges are named from an allowlist, `assay.eval.flags.MEANINGS`, and a flag outside it gets the neutral badge and is said to be one the app knows no meaning for. `token_budget_exceeded` says the outcome may reflect the cap and not the model, and `tests_modified` says the grader left the agent's changes under the test paths out and applied the task's own tests, so that it is a note on the patch and stands on a trial that passed as on one that failed.

- `environment.cache_volumes`: paths in the container that a source's test containers keep
  between them, each mounted as a named volume of the source's own — a language's build or
  package cache, for any language. Unset, no volume is mounted. A cache must not hold test
  results: Go's is told not to with `go test -count=1`. Every collector config's digest
  moves again: `environment` gained `cache_volumes`, which takes part as every field does.
- `concurrency.containers`: how many of a run's test containers may be going at once, whatever
  source and candidate asks for one. Left out, it is one container for every two of the
  machine's processors, and one at least.
- `assay web --config FILE [--port N]`: the sign-off queue and each item in a browser, at
  `http://127.0.0.1:8765`. The queue page filters by source and status; an item's page shows
  the statement and its history, the tests, the gates and leak flags, the verdicts, the brief
  and the two patches, and carries the three verdicts and the statement editor. Every verdict
  and every edit goes through the review layer, so its rows and its refusals are the
  commands'. As a statement is typed the page shows its diff and a hint of where the draft
  shows the fix — a hint, never a block. The app binds to `127.0.0.1` only, answers no other
  `Host`, accepts a form only from its own pages, shows no credential value, and runs no agent
  and no container.
- `assay web --config FILE --eval-config FILE`: read-only pages for the eval runs of the eval
  config's catalog, at `/eval/`. The run list, newest first; a run's page, holding what
  `assay eval report --json` prints with the same numbers laid out and its trials, each with
  the statement it ran against and a flag when the statement was edited since the trial was
  planned; a trial's page with its patch, its grade log, its error, its transcript and what
  the agent printed; and a comparison of any arms, holding what `assay eval compare --json`
  prints. These pages answer a GET and nothing else, and write nothing. `EvalStore.list_runs()`
  lists a catalog's runs, the newest first.
- `assay review edit-statement TASK_ID --config FILE --reviewer ID --reason TEXT [--text TEXT | --text-file F | --stdin]` rewrites the problem statement of a pending item. The new text is a new blob, the record's `problem_statement_ref` moves to it in one transaction with one audit row — the `statement_edits` table: the reviewer, the time, the reason and the refs before and after, never the text — and the old blob stays. HTML comments in the text are stripped and flagged, the catalog's canary stands once at the end, and the record's leak flags are set afresh from the new text, so the severity follows it. Only a `pending_review` record is edited; a stored statement that cannot be read or carries no canary is refused as `statement_damaged`; the same statement again writes nothing. `assay review show` lists the history, and `assay review show-statement TASK_ID [--original | --ref REF]` prints the text as it stands, as it first was, or by a ref.
- Each eval trial keeps `statement_ref`, the ref of the statement its task held when the trial was planned. A task's `content_hash` covers its base commit and its patches alone and `task_set_hash` is taken from those, so neither could tell two runs apart whose statements differ; a statement changed after a run can no longer change what the run measured. The catalog's schema is at version 14.
- Every candidate the validation refuses keeps what its test runs printed. A decision
  carries a `detail`, the refusal in one line naming the state and run it is about and
  what that run answered (`[setup failed] state C run 1: exit 1, no pytest-json report was
  found in the log`), and `runs`, one per test run made before it: its state, its number,
  its exit code and the blob holding what it printed, scrubbed of the source's credentials
  and over 64 KiB cut to its head and its tail. A state whose every run reports no test
  case, or nothing but build-failure markers, rejects as `setup_failed` naming the state
  instead of `build_failure`, `no_fail_to_pass` or `unstable_test_ids`; one such run among
  runs that reported is still `build_failure`. `assay catalog show-decision TASK_ID
  [--state S] [--run N] [--log] [--json]` prints them, and `assay review show [--log]`
  prints them for a pull that earned no record. `retention.rejection_log_bytes` (default
  64 MiB, `0` for none) caps what the catalog keeps of these logs, dropping the oldest
  decisions' first. The catalog's schema is at version 12.

- An optional per-source `statement_rewriter`, and leak detectors that are always on, for a
  statement the pull's own text stands for (`issue_tracker.allow_pull_statement`). The
  rewriter is a command given the pull's title and body, the test patch and the source's
  `language` as one JSON object, never the gold patch; what it prints becomes the statement,
  and the record keeps the pull's original text and the rewriter's command and version. A
  rewriter that fails, runs past five minutes or prints nothing rejects the candidate as
  `statement_rewrite_failed`. Rewritten or not, the statement is read for the fix: a fenced
  code block or diff hunk, a line the gold patch adds, an identifier the gold patch adds that
  neither the tests nor the base tree name, a file path only the gold patch changes. Each
  place found is kept in `statement_leaks` and flagged in `leak_flags`, and the record keeps
  the paths and the identifiers the statement was read against (`gold_paths`,
  `fix_identifiers`), so it can be read again without the base tree. Such a record always
  waits for review at severity 1 or more, and a source's `leak_reject_threshold` rejects a
  statement with more leaks than that as `statement_leak`. A ticket's statement and a source
  with no tracker are unchanged. `examples/statement_rewriter.py` is a sample rewriter that
  calls a model through a configurable command.

- An optional per-source `build_failure_as_fail`, `false` by default, for compiled languages.
  On, a test that the fix's tree reports and no run of base + test patch reports is excused
  when every such run reports its package as failed to build: a failed case of an empty
  classname in a testsuite named for the package, as gotestsum writes one. The test is read
  from the base run instead: absent there it is fail-to-pass, passing there it is
  pass-to-pass. The record keeps the excused tests with their packages, the candidate always
  waits for review at severity 1, and `assay review show` lists them. The JUnit XML parser
  keeps each case's testsuite name to tell that case by. Off, nothing changes.

- `assay collect` takes several `--config`, each a file or a glob the command expands itself
  (`assay collect --config '../assay-configs/*/assay.y*ml'`), and `--jobs N` to collect that many
  configs at once, by default every config and at most one a processor. Each config is collected
  as the command collects it alone, with every line it prints under the name of its directory;
  configs naming one catalog take turns and the rest run side by side. A config that fails
  fails alone, the end prints each config's admitted, review, rejected and errored counts,
  and the exit code is the largest of theirs. A glob that matches nothing is a usage error.
  One config file behaves and prints exactly as before; `status`, `resume`, `review` and
  `catalog` still take one `--config`.

- An optional `environment.report_path` in the collector config: an absolute path in the container,
  outside `/work`. When it is set, a run's log is the text of that file, read back from the
  container after `test_cmd` exits, and nothing the command printed is parsed, so console output
  from a test runner cannot corrupt the report. A command that wrote no file is rejected as
  `build_failure` with the path in the reason, and an empty file is a run that reported no test
  case. The path is carried on the catalog record's environment and on the task `assay eval`
  grades. Without `report_path` nothing changes.

- `review.min_brief_chars` (default 40) and `--force` on `assay review approve`. A requirements brief shorter than the minimum, or a placeholder — it says TODO, TBD, FIXME, placeholder or lorem ipsum, is one character repeated, or is the bucket's own name — is refused with `brief_guardrail` and nothing is written. `--force` approves the brief as it is, and the audit row's reasons say that it was forced and what was refused. `assay collect --dry-run` prints the test paths each source is collected under.

- `python -m tools.mutation --base REF --functions`: the run mutates the functions the change
  touched in each file under `src/`, and judges their mutants alone. A change that cannot be
  put inside functions — module-level code, an import, a class attribute, a hunk over two
  functions, a function deleted whole or renamed, a file new or renamed — takes the whole
  file. Without the option every changed file is mutated whole, as before.
- The gate on a pull request's change runs in shards on CI, one job each and at once. One
  job counts the mutants of what the change is to judge, in units a shard is given whole (one
  function of a file; a file the change has mutated whole is shared out by its functions), and
  cuts them into shards of about 600 mutants each, at most eight and none left empty. The job named `Changed files (PR gate)` reads what the shards
  found and is the gate's one verdict: it fails on a shard that failed, was cancelled, never
  ran or kept no result, shows every survivor and every mutant that came to no verdict, and
  passes a change with nothing to mutate at once. `python -m tools.mutation --base REF
  --functions --plan` says the cut; `--shard I/N` runs one shard and `--result FILE` writes
  what it found; `--join DIR --shards N --ended PLAN,SHARDS` reads them.
- `python -m tools.mutation --files FILE...`: a check by hand that mutates the files named,
  under `src/`, whole, whatever the change, and judges them as the gate judges a change. A
  file named that is not under `src/`, that is not there, or that has nothing to mutate fails
  the run and is named.

### Changed

- `concurrency.sources` is refused, naming `concurrency.candidates_per_source` in its place:
  nothing ever read it. A run takes its sources one after another, each inside the catalog's one
  lease and on the thread that makes every write to the catalog and the journal; sources beside
  each other would each need a lease, a thread that writes and a budget of test containers of
  their own. The digest of every collector config changes once more, as `concurrency` lost a
  field that took part in the document's digest and in no source's, so a run interrupted before
  this version cannot be resumed after it.
- `environment.resources` limits the collector's test containers of a source. `cpu` is a positive
  number, whole or decimal, written as text, and `memory` a whole number of `Mi`, `Gi` or `Ti`;
  the loader refuses any other text for either, where it took any string before. Every container
  the collector starts for the source — its smoke run, its runs of A, B and C and its repeats —
  runs under them, and a source that names one of the two limits that one alone. Before, the
  config read the setting and nothing else did, and the containers ran with no limit of
  processors or of memory; a source that names neither still runs so. Under a runner that cannot
  be given limits, a source that names either is a config error before its lease is taken. No
  digest moves: both values are kept as written. A record carries neither, and a trial's sandbox
  is limited by the eval config's `sandbox.cpus` and `sandbox.memory` as before.
- The review app's raw report, on a run's page, and its raw comparison, on the compare page,
  stand in a closed `<details>` under a summary that names them — "What `assay eval report
  --json` prints" — where each stood open on the page.
- An unmatched pair's reason in `assay eval compare` names what each run holds, where it named
  the field alone: `unmatched (task-set hashes differ: sha256:… in run-1, sha256:… in rerun)`,
  where it said `unmatched (task-set hashes differ)`. The JSON's `unmatched_reason` carries
  the same text, and still begins with the field's name.
- The review app's eval pages show how far each run got as a progress bar beside the words
  that say it, in the table of runs and on a run's page: the trials that finished over all the
  trials planned, a trial counting as finished whatever it ended in.
- The review app's statement editor shows the statement as it stands beside the box the draft
  is typed into — read-only, side by side where the window is wide and one under the other
  where it is not — and the preview's JSON answer carries `diff_lines`: each line of the
  unified diff with its kind (the file headers, a hunk's header, a line added, a line removed,
  a line both share) and its text, so that an addition and a removal are each drawn in their
  own colour. `diff` is as it was.
- On the review app's pages a severity, an admission status and a leak flag is a badge: a small
  span whose class names the group it belongs to and, for a value the app knows, the value
  itself; any other value gets the neutral badge, and no value's text is ever made part of a
  class. The queue badges each row's severity and leak flags, an item's header its admission
  status and severity, and the gates' line of leak flags each flag.
- The review app's pages have one design system: colour and spacing as tokens, light by
  default and dark under `prefers-color-scheme`; tables with zebra rows, a heading that stays
  while the table scrolls and numbers at the right edge of their column, each in a scroll box
  of its own so a wide table never widens the page; styled form controls, with a submit button
  primary, a button that only asks for something secondary and Reject danger; and a layout that
  holds down to a 400px window. Every page opens with the same top nav — Review queue, and Eval
  runs when the app has an eval config — where the queue and the eval pages each wrote their
  own links. The content security policy is as it was, and nothing is inline.
- The mutation gate on a pull request cuts a function that has more mutants than a shard's share
  across the shards, and each shard is asked for its share of them by name. A shard is cut for
  about 150 mutants, where it was 600, so one function of many mutants no longer sets the run's
  time. No mutant is judged less: every mutant of the change runs, each in one shard. Measured
  on CI over one change, 1,161 mutants in 25 functions: in two shards the slowest took 35m01s and
  the run 36m00s; in eight, of 144 to 147 mutants, the slowest took 22m13s and the run 23m01s.
  About nine minutes of a shard go before its mutants begin to run, so that is the floor a shard
  has now.
- `tools.mutation` asks mutmut's generator for a changed file's mutants once in a run. Its plan
  asked twice — once to learn which of a file's functions have any, and once to count and name
  them per function — and a shard job, which makes the plan again before it cuts its part out,
  asked as much again. Measured on one machine over one changed file of 1,576 mutants, twice
  before and twice after: the plan step took 48.3 s and 48.5 s, and takes 24.1 s and 24.5 s.
  What a shard spends before its first mutant is otherwise mutmut's own, and is as it was: in
  every shard one statistics session over the whole test suite, a clean run of the tests of its
  functions and a forced-fail check. No mutant is judged less: the same names are asked for.
- The clone a run makes of a source reached over a transport (`https://`, `ssh://`,
  `git@host:path`) is kept between runs, in a directory of the catalog's own inside one of
  the account's under the system's temporary directory (both with no access for any other
  account), and fetched into instead of being cloned again. The first
  candidate that needs it checks it — every object whole by `git fsck`, and its origin the
  source's clone URL — and fetches every branch of the remote. A clone that is missing,
  broken or made of another repository is made afresh; a remote that cannot be reached is
  the source's error, as before, and the clone stays. A private source's fetch is lent its
  credential as its clone is. A source reached by a path on this machine keeps no clone:
  git clones from a path by linking the objects, which costs less than the check does.
  `retention.clone_cache` (default 14 days; the smallest value is `1s`) is how long a kept
  clone lives: each run dates the clone of every source it reaches, and removes, as it
  begins, every clone of the catalog that no run has dated for that long. Before, the
  setting was read and nothing used it, and every run cloned afresh. A source's work
  directory is emptied at the source's end, the run's clone with the rest.
- A source's candidates are taken together. `concurrency.candidates_per_source` (default 8, at
  least 1) says how many are in a worker's hands at once, each on a thread of its own and
  never more than the run's `concurrency.containers`; before, the config read the setting and
  nothing else did, and a source's candidates went one after another. Every write to the
  catalog and to the journal is made by the thread that lists — a worker's calls on either are
  run there — and that thread takes the candidates back in the listing's order, up to the
  first that has not finished (one still going, or one cut short when another's failure
  ended the run): the records, the decisions, the watermark and the journal's pages are
  those of a run one candidate at a time, and a crash, an interrupt, a lost lease or the bound
  of `max_pulls_per_run` leaves the rest to the next run, as before. The run's cache clone is
  made by the first candidate that comes to need trees, under one lock. With
  `candidates_per_source: 1`, with `containers: 1`, or under a runner that cannot end a run
  going on another thread, candidates are taken one after another, as before.
- A candidate's validation runs its repeats of C beside its repeats of B, where the run's
  budget of containers (`concurrency.containers`) has one to spare: the smoke run first and
  alone, then each run of B with the run of C of its number on another thread, and the runs
  of C asked for afterwards handed the answers of those. The verdicts and the records are
  those of the one-at-a-time validation. Two things differ: a validation that ends among its
  runs of B has had runs of C made for nothing — never more than its runs of B, and one still
  going is stopped — and the lease is renewed before each start on the thread that validates,
  which covers the run set beside that start. With `concurrency.containers: 1` a validation
  runs its test containers one after the other, as before; a repository whose tests cannot run
  in two trees at once — a test that listens on a fixed port, or writes outside its tree —
  wants that.
- `environment.test_parallelism` is refused, naming `concurrency.containers` in its place:
  nothing ever read it. Every collector config's digest changes once more, as each source's
  environment lost a field, so a run interrupted before this version cannot be resumed after
  it.
- An eval config file that leaves out `max_parallel` no longer runs two trials at once: the
  run takes as many as the machine holds, one trial for every `sandbox.cpus` processors and
  for every `sandbox.memory_mb` of memory, whichever holds fewer, and one at least (four on
  eight processors with the default sandbox of two). A number written in the config is that
  number, as before. On the OpenShell backend a file that leaves it out runs the backend's
  limit, and that limit's default goes from 2 to 8: the most that was measured at once on one
  gateway. A document given to `parse_eval_config` in code keeps both defaults of 2. The
  digest of a config that leaves `max_parallel` out changes with this — and, on the OpenShell
  backend, so does the digest of one that leaves the limit out — so a run interrupted before
  this version resumes only with `max_parallel: 2` written in its config, which is what it ran
  with, and there with `sandbox.openshell.max_parallel: 2` as well.
- Every collector config's digest changes twice: each environment gained `report_path` and each
  source gained `build_failure_as_fail`, and both take part in the digest as every field does. A
  run interrupted before this version cannot be resumed after it, because `assay collect resume`
  refuses a config whose digest no longer matches the run's.
- A test run that reports no test case at all is a build failure, whatever its exit code:
  an empty log, output that is no report, or a report with no test in it. `assay eval` grades
  such a trial `invalid` with `build_failure` and keeps the reason as the first line of its
  grade log; `assay collect` rejects the candidate as `build_failure`. Before, a test command
  had to write a one-case fallback report itself and force a non-zero exit, and one that
  forgot the exit step let a run exit 0 with no tests graded as `unparseable_report` (eval) or
  `unparseable_log` (collect). The five sample tasks no longer carry that fallback shell, so a
  patch that does not build now grades `invalid` (`build_failure`) where it graded
  `failed_tests` on the fallback's case. A report with at least one test case is never a build
  failure, and a report that is present but cannot be read is still `unparseable_report` or
  `unparseable_log`.

- The default `test_paths` takes the names JavaScript and TypeScript give their tests (`*.test.ts`, `*.spec.ts`, `*.test.tsx`, `*.spec.tsx`, `*.test.js`, `*.spec.js`, `*.test.jsx`, `*.spec.jsx`, `*.test.mjs`, `*.test.cjs`) and files under `__tests__/`, beside the test directories and file names there always were. The default is one list, read by the collector's split, the grader's reading of a patch and the dry run alike. Every collector config's digest moves again: `review` gained `min_brief_chars`, which takes part as every field does.

### Fixed

- A dry run of `assay eval run` refuses what the real run refuses before its first trial, and an attempt's directories are opened again wherever one is taken away or copied over, so a directory an agent or a run left closed holds nothing hostage. The dry run used to answer `dry_run` at exit 0 for a config the run itself would refuse before any trial: an arm that names an MCP server or a hook its harness's adapter has no way to give, or arguments its adapter gives a command none, or a setup command its backend cannot run. It asks what would stop the run now, and answers it as the run answers it — `failed` at exit 1, the run's own words, the counts a run of the same command would plan — and nothing is made or recorded: no run, no trial, no sandbox, no tree. A dry run that passes them answers `dry_run` at exit 0 with the planned count, as it did, and says of a setup command no selected task is from what the run says of it. An adapter of a name nothing serves is said in a dry run too, as it is said to a run. And a directory left closed to its owner — by an agent, a command or a run before — no longer holds an attempt's directories: where the trial's work tree is made over what a killed run left, where the tree is taken back from the sandbox, where the OpenShell backend lands a tree through its staging, and at the end of the trial, with or without a setup command, what stands there is opened again to its owner first. The opening is one function, `assay.eval.trees.open_again`, which the setup path's own opener now calls; a plain file handed over is left alone, and a directory of another user's, whose mode cannot be set, is left as it is. A run interrupted while an agent had left a directory closed in its work tree leaves nothing behind, and a resume of it no longer dies on the copy.
- A trial the run still held stayed `running` once an interrupt ended the run: one whose worker
  had given up to it while other trials ran beside it, one whose result was being recorded, one
  claimed before any worker had it. Each is put back now, and as well when something that is no
  error of a trial's ends the run; a trial whose result was recorded stands. `assay eval status`
  shows none of them running after an interrupted run. Where what ends the run is no
  interrupt — a worker's `SystemExit`, an error of the run's own — the run says `failed`
  and no longer `running`, as a run still going on does. A resume ran such rows before
  too, putting back every one left `running`, and continues such a run as it continues an
  interrupted one.
- `assay eval report` printed an arm's line as `harness=claude )` where the version of its
  harness was not recorded, and its JSON held an empty string for the version. The line reads
  `harness=claude version unknown)`, the words the review app's pages use, and the JSON holds
  `null`: nothing was recorded, and no version is invented. Where a version was recorded both
  are as they were.
- The compare page and the trends page said of any page holding a run that set a per-trial
  token cap that token-cap counting changed in PR #271, and that runs are not marked with the
  rule they used. A run records its rule now, and each page names the runs whose caps are not
  all counted by one recorded rule. Where two or more rules were recorded, each is said in its
  own words with the runs that recorded it — "The token-cap rule differs: a token read from
  the provider's cache counts as a tenth of one (run-b) and cache_read_fifth is not a
  token-cap rule this app knows the words of (run-c)." — and where a run recorded none, that
  run is: "The token-cap rule is not recorded for run-a." Of such a run the note says no more:
  it was planned before rules were recorded, and nothing stored says under which rule its cap
  was counted. Where every capped run on the page recorded one rule, nothing is said. A cap on
  the OpenShell backend, which counts no tokens, is passed over, and a run is named once
  however many of its arms are chosen.
- A run's page showed an arm's cost as one sentence in the narrowest column of its arms table:
  111 pixels at 1280, where the table takes its whole box, for 139 characters once the note of a
  cut-off stood in it, and a row of the table stood 289 pixels high — 97 and 332 under a classic
  scrollbar's fifteen pixels, which leave the page that much narrower. The cost cell says its
  total, its mean per trial, its mean per passing trial and how many trials had a cost each on a
  line of its own, and the note of a cut-off stands on a line of its own beside the tokens and
  beside the cost; read without the line breaks, each cell says what it said. The cells of the
  arms tables, a plan's too, stand half a rem from the edges of their columns, and a run's
  keeps 11rem for its cost column, so that at 1280 it still stands in its box with every column
  in view and a figure of the cost on one line: a row stands 143 pixels high there — 164 under a
  classic scrollbar — and in a window 1280 by 900 the table no longer scrolls in its box. In one
  1280 by 600 it scrolls by what its rows have over the box, and its last row stands clear of
  the heading. Under 30rem a run's arms table gives its tokens and cost columns 14rem, as it
  scrolls sideways there whatever its columns take: a row stood 457 pixels high in a window 400
  by 800, taller than the room under the heading that stays, so that at the end of the table's
  scroll its last row had its first 100 pixels under the heading — 76 in a window 1280 by 450,
  and 280 in one 400 by 500. A row stands 143 pixels high there now, and none stands under its
  heading, under either scrollbar. Every rule of a table's box is as it was. A chart is drawn
  up to 40rem wide, where it was 36rem: its text grows with it, and at 40rem it is 20 pixels,
  the size of a section's heading. The compare page's table of arms kept its column headings on
  one line and so scrolled sideways in a window 1280 pixels wide, its last two columns out of
  view; in a window of 30rem and more its headings wrap now, as a run's arms table's do: in one
  1280 pixels wide every column is in view, and from 30rem up to a window that holds it the
  table is 1124 pixels wide where it was 2035, and still scrolls sideways. Under 30rem the
  headings stay on one line, where the table scrolls sideways whatever they do. The rule that
  lets them wrap reaches that table alone: it names it by an eighth column, which a run's own
  table of pass rate per arm does not have, so that one keeps its headings on one line in every
  window of 30rem and more.
- The compare page's table of arms printed "not defined" in an arm's Wilson CI column where its
  report gave it none, and said no more. A Wilson interval counts passes out of tasks that are
  each one yes or one no, so it is not defined for an arm with a task that scores between 0 and
  1 — one whose epochs split, two of three —, for an arm no trial of which finished and for one
  with no valid trial. A note under the table says the rule and names each arm charted that has
  no interval, with which of these it is and, for a task, the first as task ids are sorted with
  its passes over its valid trials; where every arm charted has an interval, no note stands.
  The cells say what they did. `assay.eval.metrics.split_tasks` gives the tasks of an arm that
  score between 0 and 1, each with its passes over its valid trials.
- A chart's colour follows the series and not its place on the page. The compare page coloured
  an arm by the order it was chosen, so a model was one colour when its arm was chosen first
  and another when chosen second, and the trends page coloured a model's series by the order
  its runs were first met: one model was not one colour on the two pages. A point, a spot or
  a series now takes its colour from a key — a digest of it, the same on every page, in any
  process and in any order — which the pages give as the arm's model, or as its harness where
  the arms charted are all of one model, and as the series' name on the trends page, where
  the shape goes with the colour. Where two keys fall on one colour of the eight, the first as
  text is sorted keeps it and each other takes the first colour no key on the chart falls on,
  and shares only where the palette has none free. So a key alone on its colour has it on
  every page, and one moved has the colour its chart gives it, which two charts keeping
  different company may give differently; the charts of one page tell their keys apart alike,
  so its chart and its scatter of cost against pass rate draw an arm in one colour.
  `assay.web.charts.colours` gives each key its colour. Where every arm on a chart is of one
  model the arms are keyed by harness there, as the trends page keys a series by its name, so
  an arm is not one colour across charts that key differently.
  The fourth chart colour, `--chart-4`, is a crimson now, where it was an ochre a step from
  the orange: with any two colours able to share a chart, every two of the eight are told
  apart under each of the three kinds of colour-blindness, in both themes.
- The review app's eval runs page, `/eval/`, is titled Runs, as it is headed; before, the
  title said "Eval runs" where the page's heading said Runs.
- The review app's statement preview can reach its own origin. Its content security policy
  names `connect-src 'self'` and no other directive moves; before, a browser blocked the
  preview's fetch under `default-src 'none'` and the page said the preview could not be asked
  for. A prose block — the problem statement, and a text of its history — wraps a long line
  and keeps the line breaks. A patch and the preview's diff still scroll sideways.
- The cap on a trial's tokens (`budget.max_tokens_per_trial`) counts a token read from the provider's
  cache as a tenth of one. The gateway held every token as one, and a cache read is charged at about
  a tenth of an input token, so one trial was cut off at 606,728 tokens, 576,327 of them read from
  the cache, against a cap of 600,000. The gateway's refusal says how the cap counts, and a run's
  page in the review app names the cap with the same words. What a trial stores as its tokens does
  not change, and neither does grading. A run recorded before this was held to the old count, and
  nothing it stored says which rule it ran under.

- A collector config's `catalog` written as a path is read against the config file's
  directory: a relative path names a directory beside the config and an absolute one is that
  directory, each loading as the `file://` URI of the same place. Before, only a `file://`
  URI with an absolute path was accepted, so a config kept outside the clone could not name
  its store relatively.

- A config error names the file it was found in and the key it is about: `assay: <file>: <key path>: <message>`, with the file as the command was given it. A run over several configs names the file of each one's own errors.

- The gateway container's docker double (`assay.testing.FakeGatewayDocker`) has the entry
  point it starts bind ports the system gives it and say which it bound, and sends each call
  to the port it said. Before, it chose two ports for the entry point to bind later, and
  started a container again, up to three times, when another process took one in between.

- Every pytest session of a mutation run keeps its temporary files under a root of its own,
  named with its own process number and taken away when it ends. The sessions ran under one
  directory, where each re-makes the `pytest-current` link as it starts and takes it away at
  its end, and one that looked at the link in the moment another had taken it ended on
  `FileNotFoundError` before it had said anything of its mutant. `python -m tools.mutation
  --clean-temp` takes away the roots that sessions killed before they ended left behind, as
  every run does before it starts.

- A mutant whose tests ran out of time counts as caught, as mutmut counts it, and is run no
  more. One whose session ended without a verdict, or that crashed, is reported as
  `inconclusive`, with what it changes, in the log and in the step's summary, and fails the run
  nothing. Under an entry on the allowlist neither is a kill, and the entry stays. Before, every
  mutant the tests did not settle was run once more with twice its time, which on a loaded
  runner cost a hanging mutant its time limit twice; and before that a mutant whose tests ran
  out of time counted as killed, so an allowlisted one was refused as one a test had killed.

- A mutant on the allowlist that a test is said to have killed is asked for again once, with
  the time limit of the first run, before its entry is refused as one the tests have made
  unneeded. Killed
  again, the entry is refused as before, and the refusal names the tests that failed under it;
  not killed again, the entry stays, and the kill is told as a warning of the run, with the
  test that failed the first time. Before, one failure under such a mutant refused its entry.

- A test that failed under a mutant on the allowlist, and one that failed under a mutant asked
  for again, is told with what it printed: the line it failed on and what the exception said,
  in the log of the run and in that of the job that reads the shards. Before, the refusal and
  the warning named the test alone. What it printed is told as a traceback is, without the
  frames of pytest's and of mutmut's own running of the test.

- In the gate on a change a mutant that is on the allowlist is not run: the gate fails on a
  survivor no entry allows, and the nightly run is the one that judges the entries, running
  every allowlisted mutant and asking for one again that a test is said to have killed. The
  gate's log says how many it left out. An entry is held to the lines its mutant changes there
  as everywhere: one whose mutant changes other lines is refused by the gate all the same.
  Before, the gate ran every allowlisted mutant of a change and asked for one again that a test
  killed.

- The nightly run's check fails when the parts' job did not end in success, and says so under
  the table of the night. A part fails on an entry of the allowlist it refuses, and what the
  part kept says nothing of that. Before, the check passed on what the parts wrote, and the
  part alone was red.

- A session under a mutant is held on Linux to a memory allowance, two gibibytes over what it
  has as it starts. mutmut limits a session in time and not in memory, and a test that ran into
  a loop a mutant made endless took the runner's memory until the runner was shut down, and
  with it the part of the nightly run. Past the allowance the test fails on `MemoryError`, and
  the mutant is killed as by any failing test. mutmut's own sessions, which run no mutant, are
  held to nothing.

- The gate on a change fails when more than three mutants come to no verdict, or more than a
  thousandth of its mutants where that is above three. A few are the tests' own silence on a
  loaded machine; before, any number failed nothing, and a gate in which every mutant came to no
  verdict passed. The job that reads the shards holds what all the shards left with no verdict to
  the same rule. A nightly run's part is failed on none of them.

- The mutation run on a change with nothing under `src/` to mutate passes. The job that would
  run the shards is not started, and GitHub shows it as skipped; the job named `Changed files
  (PR gate)` is the check to read as before, and the run's summary says `Nothing to mutate` and
  why, in the plan's words: no file under `src/` changed, or the change touched no function
  mutmut makes a mutant of. Before, that job was started on a matrix with no shard in it, which
  GitHub ends in failure, and the run was marked failed while the gate was green. `--plan`
  prints `why=WHY` where it prints no shard.

- The Docker job builds the Java sample's image before its tests, through the cache BuildKit
  keeps in the workflow's cache. On a run after the first of its branch the tests' own build of
  that image downloads nothing, until the sample changes. Its one step that downloads from
  Maven Central was refused with 429 on the runner in two runs of 13 December 2026. Maven asks
  three times more and gives up half a minute in, so the sample's Dockerfile makes it ask ten
  times. The build goes through `docker/build-push-action`, which the workflows did not use
  before: the runner gives the cache's variables to actions and to no script.

## [0.1.0]

_Unreleased — initial release pending publication._

### Added

- Collector CLI (`assay collect`) with a persistent run journal, funnel status reporting
  (`assay collect status`), resumption (`assay collect resume`), `--dry-run` config and
  credential validation, and `--no-wait` lease handling.
- GitHub sources (public and private repositories on github.com and GitHub Enterprise via
  `host`), GitHub Issues support (`none` and `github_issues`), and source management
  (`assay source add` and `assay source remove` with `keep` or `retire` retention policies).
- Private-source authentication via a host-bound credential helper where configs store
  credential names (`token_env`, `token_file`, `token_secret`, or `basic`) rather than values,
  with resolved secrets scrubbed from logs, errors, and stored records.
- Dockerfile environments with static recipe linting (refusing unpinned base images and
  unpinned `pip install` requirements, warning on build-time network fetches), staged
  test-free build contexts, digest-pinned built or prebuilt images, `pytest_json` log
  parsing, configurable snapshot history (`none` or `shallow`), and configurable flake
  policies (`instance` or `test`).
- Review queue (`assay review list`, `show`, `approve`, `reject`, and `request-changes`) for
  inspecting and deciding on candidate tasks.
- Local `file://` SQLite task catalog (`assay catalog list`, `show`, and `retire`) with
  metadata filters and immutable blob storage.
- Evaluation harness (`assay eval tasks`, `run`, `status`, `report`, `compare`, and `replay`)
  on the Docker backend, isolating each trial in its own container with a credential-holding
  gateway container so agents reach only configured model API endpoints and never see real
  tokens.
- OpenShell sandbox backend (`sandbox.backend: openshell`) where OpenShell's gateway holds
  model credentials, gated on passing recorded OpenShell readiness checks.

[Unreleased]: https://github.com/hagel86/assay/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/hagel86/assay/releases/tag/v0.1.0
