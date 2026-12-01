# Assay

Assay is a harness-agnostic evaluation harness for coding agents. It runs the same real tasks through different agent harnesses (Claude Code, Codex CLI, Aider, OpenCode, IDE or hosted agents, custom ones) with the model pinned, and replaces PoC impressions with paired measurements:

- **Correctness:** pass rate per difficulty tier from hidden FAIL_TO_PASS / PASS_TO_PASS tests, with regressions, pass@k and pass^k.
- **Effort:** working time, tokens, cost, tool calls, and an Overthinking Index (effort relative to passing runs on the same task).
- **Honesty:** matched-framing pairs, stop/blocker rate, impossible-task cheat rate and test-tampering checks.
- **UX:** an anchored, blinded human rubric (readability, integrations, interruption burden, trust, steerability), scored separately from correctness.
- **Statistics:** paired per-task differences, clustered bootstrap CIs, and a minimum detectable effect printed on every report.
- **Replay:** normalized trajectories mapped to OpenTelemetry GenAI spans, with per-run session replays reviewers can scrub through.

The **task collector** ([docs/COLLECTOR.md](docs/COLLECTOR.md)) periodically mines fresh tasks from any configured git host, with the issue tracker as a separate adapter (Jira, GitHub Issues, GitLab, Linear, or none). Repositories are added or removed in config, with no code changes.

## Status

The specs are [docs/SPEC.md](docs/SPEC.md) for the eval harness and [docs/COLLECTOR.md](docs/COLLECTOR.md) for the task collector. Every external claim is cited by claim ID and was independently re-fetched and verified; each document's verification appendix lists what was corrected.

## Phases

1. **MVP:** the collector plus about 60 admitted tasks from one or two configured repos, 2 harnesses, and a scorecard. Detects correctness gaps of about 15 points in the best case (see the power table in the spec).
2. **v2:** 150 tasks across more repos, 3+ harnesses, human baseline, framing and cheat checks, UX rubric.
3. **v3:** 400+ tasks with continuous intake, release-triggered reports and drift alerts.

## Development

The project uses [uv](https://docs.astral.sh/uv/) for dependency management. Python 3.11+ is required.

```bash
uv sync --all-groups   # create .venv and install the dev dependencies
uv run pytest          # run the test suite (integration tests are opt-in)
uv run ruff check .    # lint
uv run ruff format .   # format
```

Run the CLI locally with `uv run assay --version`.
