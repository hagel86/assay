# Testing languages other than Python

A task is graded from the machine-readable report its test command prints. Two log
parsers are implemented, both offered by one registry (`src/assay/parsers/__init__.py`):

| `log_parser` | What it reads |
|---|---|
| `pytest_json` | pytest's `--json-report` document |
| `junit_xml` | JUnit XML, from any producer that writes it |

This page is about `junit_xml`. The parser (`src/assay/parsers/junit_xml.py`, standard
library only) reads every JUnit XML document in a log — one `<testsuites>` document, or
one `<testsuite>` document per class printed one after another — as one report. A
`<failure>` or `<error>` child is `FAILED`, a `<skipped>` child is `SKIPPED`, a case
with neither is `PASSED` (a case with several: `FAILED` beats `SKIPPED` beats `PASSED`).

The five sample tasks under `tests/sample_tasks/` grade end to end through
`log_parser: junit_xml`, one per language, each by a real Docker test
(`tests/test_sample_task_<language>_docker.py` in CI's Docker job). What each ran:

| Language | JUnit producer (version) | Toolchain (image, pinned by digest) | Sample |
|---|---|---|---|
| TypeScript | jest-junit 16.0.0 with Jest 29.7.0 | TypeScript 5.6.3, ts-jest 29.2.5, `node:22-bookworm-slim` | `tests/sample_tasks/typescript/` |
| Go | gotestsum 1.13.0 | Go 1.24 (`go.mod`), image `golang:1.24.13-alpine3.23` | `tests/sample_tasks/go/` |
| Rust | cargo-nextest 0.9.152 | Rust 1.86, image `rust:1.86-slim-bookworm` | `tests/sample_tasks/rust/` |
| Java | Maven Surefire 3.5.2 (JUnit Jupiter 5.11.4) | Maven 3.9.16, Temurin 21, image `maven:3.9.16-eclipse-temurin-21-alpine` | `tests/sample_tasks/java/` |
| .NET | JunitXml.TestLogger 8.1.0 (xUnit 2.9.2) | .NET 8 SDK (`net8.0`) | `tests/sample_tasks/dotnet/` |

The parser's own tests (`tests/test_junit_xml.py`, fixtures under
`tests/fixtures/logs/junit/`) also read real reports of jest-junit 17.0.0 with its
default templates (Jest 30.5.2), Vitest 5.1.2 (`--reporter=junit`), Gradle 8.14.8 and
trx2junit 2.1.0. Those four have no sample task: no project of them is graded end to
end here.

## Point a JUnit XML producer at assay

### The test command

A graded run is one command in one container: `docker run --network none -v
<tree>:/work -w /work <image> <test_cmd>`. The command writes its JUnit XML to a file
and the environment names that file in `report_path`: after the command exits, assay
reads the file out of the container, and the log is the file's text. What the command
printed on the way — progress, a compiler's errors, a reporter's own echo — is not
parsed and cannot corrupt the report. So the command must:

1. run the tests,
2. write the JUnit XML to the file `report_path` names,
3. keep the test run's exit status.

In the shape every sample uses (`/bin/sh -c`):

```sh
<the test command, writing /tmp/junit.xml>
exit $?
```

A reporter that writes into the tree copies its file out at the end (the tree is
mounted at `/work`, and the report file may not be under it), and one that writes a
file per test class joins them:

```sh
HOME=/tmp cargo nextest run --offline --locked; r=$?
cp target/nextest/ci/junit.xml /tmp/junit.xml
exit $r
```

```sh
HOME=/tmp mvn -B -o test; r=$?
cat target/surefire-reports/TEST-*.xml > /tmp/junit.xml
exit $r
```

Nothing has to be removed first: each run is a container of its own, and no file is
there until this run writes it. A run that wrote none is a build failure
(below), its reason naming the file.

Name the parser and the file on the source's environment in the collect config:

```yaml
environment:
  test_cmd: [/bin/sh, -c, "<the command above>"]
  log_parser: junit_xml
  report_path: /tmp/junit.xml
```

`report_path` is an absolute path in the container, outside `/work`: the tree is the one
place a run shares with what came before it, and a report left in it would be read as
this run's.

Without `report_path` the log is the command's standard output and standard error
joined, and the parser reads the XML out of that one text. The command then prints the
file the reporter wrote (`cat /tmp/junit.xml`), and nothing else it prints may read as
a document.

### What a build failure grades

A toolchain that writes no report on a build or import failure (cargo-nextest, Maven,
Gradle, .NET) leaves the log without any `<testcase>`. That is not a test result, and
the command does not make one: a run that reports no test case at all is a build
failure, whatever its exit code. Assay says so itself. The trial grades `INVALID` with
`build_failure`, and the first line of its grade log is the reason — no report was
found, or the report holds no test case — ahead of what the runner printed. A command
that wrote no report file is the same failure, and its reason names the file. A command
in the shape above is all a source needs. Jest is the same case in another shape:
jest-junit writes a `tests="0"` document on a compile failure, and a document with no
test case is no report either.

What a build failure is not: a report with some test cases in it, even where other
packages failed to build. gotestsum writes a broken package's failure as one case named
`TestMain` with an empty `classname`, beside the cases of the packages that ran; the
grade is then `failed_tests` on the task's own ids, not `INVALID`. During collect the
report is compared like any other by default: B holds the broken package's case where C
holds the package's tests, and the candidate is rejected as `unstable_test_ids`.

A Go source that wants these candidates sets `build_failure_as_fail: true`. The broken
package's case is then read as what it is: gotestsum names it `TestMain`, gives it no
`classname` and sets it in a testsuite named for the package. The package's tests are
excused from B and read from the base run instead — a test the base does not have is
fail-to-pass, one it has and passes is pass-to-pass — and the candidate waits for review,
where the statement is checked for the new API those tests use. A test command's own
fallback case excuses nothing: its testsuite names no package of the report
([docs/COLLECTOR.md](COLLECTOR.md#55-validation)).

A test command that writes its own fallback case — one `<testcase>` with a `<failure>`
child — keeps grading exactly as it did: a report with a case in it is a report.

### The id of a test

A test's id is assembled from the raw XML attributes, never stripped or folded
(comparisons across runs fold case and trim around the whole id):

- `classname::name` when the case's `classname` is non-blank;
- otherwise `<innermost non-blank <testsuite> name>::name`;
- otherwise `name` alone.

What each producer puts there, and a real id from the sample that ran it:

| Producer | `classname` | `name` | An id as the sample graded it |
|---|---|---|---|
| gotestsum | the package's import path | the test; a sub-test `TestParent/sub_case_one` | `example.com/assay/gosample::TestMedianOfTwoValuesIsTheirMean` |
| jest-junit, `classNameTemplate: "{filepath}"`, `titleTemplate: "{title}"` | the test file | the title | `src/slug.test.ts::trims the dash left by a trailing punctuation mark` |
| jest-junit, default templates | the describe chain and title as one string | the same string | (no sample task; read from the parser's tests) |
| Vitest | the test file | `describe > describe > test` | (no sample task; read from the parser's tests) |
| cargo-nextest | the test target | the module path | `caldate::it_leap_years::a_year_divisible_by_400_is_a_leap_year` |
| Maven Surefire | the class | the method; a parameterised one `parameterizedTest(String)[1]` | `com.example.greet.GreetingServiceTest::greets_the_person_by_name` |
| Gradle | the class | the method `()`; a parameterised one `[1] alpha` | (no sample task; read from the parser's tests) |
| JunitXml.TestLogger | the fully qualified class | the method; a parameterised one `ParameterizedTest(input: "beta")` | `Assay.Sample.Tests.StatsTests::Median_OfEvenLengthList_ReturnsMeanOfMiddleTwo` |
| trx2junit | the class (as `--logger:trx` wrote it) | the same | (no sample task; read from the parser's tests) |

Make the id unique per test. jest-junit's defaults repeat the describe chain in both
halves; give it `classNameTemplate`/`titleTemplate` as the sample does. Gradle's
parameterised display name (`[1] alpha`) shows only the argument — name the argument
so two parameterised methods cannot collide.

### A repeated id is refused

Two test cases with the same id anywhere in the log — across suites and across
documents — are an error, never a merge: the trial grades `INVALID`
(`duplicate_tests`), and during collect the run rejects as `duplicate_tests`. Nothing
is silently dropped or merged.

### What refuses a log outright

- A document type or entity declaration anywhere in it — the parser refuses DTDs
  against XXE and entity-expansion attacks. A toolchain that prints `<!DOCTYPE html>`
  at the start of a line of its own output makes the log unparseable.
- No JUnit XML document (a document whose root is not `testsuite`/`testsuites` is
  none), or no `<testcase>` in any of them. That is a build failure, not an unparseable
  log (see above).
- A test case with a missing or blank `name`.
- More failed-candidate scanning than the parser's scan budget — 1 MiB of bytes fed
  to candidate starts that fail to close as documents. A log of thousands of unclosed
  pseudo-documents is refused, not read forever.

## The task image

- **Pinned installs.** The recipe lint refuses an unpinned base image or an unpinned
  install by any supported package manager — pip, npm, Go, cargo, Maven, Gradle,
  .NET — and warns where a command may rewrite the lockfile it reads. The rules and
  the lockfiles that count as evidence are in
  [docs/COLLECTOR.md](COLLECTOR.md#54-environment).
- **Bake dependencies outside `/root` and `/work`.** The grading container runs as
  the host's `uid:gid` (`/root` is `0700`, unreadable by it) with `--network none`,
  and the run's tree overlays `/work`. So the samples bake module caches to paths
  like `/node_modules`, `/opt/gomodcache`, `/opt/cargo`, `/opt/m2`, `/opt/nuget`,
  `chmod -R a+rX` (or `a+rwX` where the toolchain writes), and point every writable
  cache (`HOME`, `GOCACHE`, `CARGO_TARGET_DIR`, `MAVEN_CONFIG`, `DOTNET_CLI_HOME`)
  at `/tmp`.
- **The process limit.** The grading container runs with `--pids-limit 512`,
  `--cap-drop ALL`, `--security-opt no-new-privileges` and `--init`. Cap thread
  pools to fit: the samples set `GOMAXPROCS=2`, `CARGO_BUILD_JOBS=2`,
  `-XX:ActiveProcessorCount=2`, `-m:1`, Jest `--runInBand`, nextest
  `--test-threads=1`.
- **The time box.** A graded run over its `grading.timeout` (default 15 minutes, in
  the eval config) is killed and the trial grades an infra error (`grade_timeout`),
  not a test result. Collect's validation has its own time box
  ([docs/COLLECTOR.md](COLLECTOR.md#55-validation)).
- **Credentialed Docker evals need `python3` in the task image.** Before a run with
  a credentialed arm, assay probes host isolation by running a small probe with
  `python3 -c` inside a container of the task's image. A task image without
  `python3` stops that run before it starts (an arm with no credential does not run
  the probe).

## Current limitations

- The default protected globs of the eval config are Python's (`conftest.py`,
  `pytest.ini`, `tox.ini`, `setup.cfg`, `pyproject.toml`, `setup.py`,
  `sitecustomize.py`, `usercustomize.py`, `*.pth`). For a non-Python task, set
  `grading.protected_globs` and `grading.test_paths` in the eval config to name the
  build and test files the agent must not touch (a `pom.xml`, `Cargo.toml`,
  `package.json`, `*.csproj`, `*Tests.cs` and the like). A `*.test.*` or `*.spec.*` file
  in TypeScript or JavaScript, and a file under `__tests__/`, is a test path by default.
- An id is stored as the XML spells it and compared after folding case and trimming:
  a task whose id list differs only in case or spacing from what the producer wrote
  still matches. But two distinct ids in one collect run that fold to the same key
  reject as a case collision, and in a graded run one id reported with two different
  statuses is disputed and grades `INVALID` if it is a required test.
- Without `report_path`, the log is standard output and standard error joined into one
  text; the parser reads XML documents out of that one text and has no way to tell
  which stream a line came from.
- A report file is decoded as UTF-8, like the output; one in another encoding is read
  with its undecodable bytes replaced, and its test ids then hold the replacement
  character.
- There is no check of the report's own counts against the cases it lists (JUnit's
  `tests`, `failures` attributes are not compared); a producer that misreports its
  attributes is read by its `<testcase>` elements alone.
