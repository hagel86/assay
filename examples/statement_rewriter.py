#!/usr/bin/env python3
"""A sample rewriter for ``sources[].statement_rewriter`` (COLLECTOR section 7).

A source that lets a pull's own text stand in for a missing ticket may name a rewriter.
assay runs it with one JSON object on its standard input, the pull request's title and
body, the test patch and the repository's language, and reads the rewritten statement from
what it prints. The gold patch is never sent.

This script has a model write the statement. It gives a prompt to the shell command named
by the environment variable ``ASSAY_REWRITER_MODEL_COMMAND``, which reads the prompt from
its standard input and prints its answer, and prints what the command printed. For
example, beside a config that names the script::

    sources:
      - id: widget
        language: go
        statement_rewriter: [python3, examples/statement_rewriter.py]

run::

    ASSAY_REWRITER_MODEL_COMMAND="llm -m gpt-4o-mini" assay collect --config collector.yml

The script needs the Python standard library alone: assay depends on no model SDK. What the
rewriter is given leaves the machine for wherever the model command sends it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

VERSION = "1.0.0"
MODEL_COMMAND = "ASSAY_REWRITER_MODEL_COMMAND"

# What the model is asked for: a statement the way an issue would have put it, naming the
# public API the tests call and nothing of the implementation.
ASKING = (
    "You rewrite a merged pull request's description into the problem statement of a",
    "software engineering task. The statement is all whoever solves the task will read.",
    "",
    "Write what an issue would have said before the change: the observable problem, or",
    "the behaviour asked for, and how to tell that it is fixed.",
    "",
    "- Name the public API the tests call: types, fields, function signatures.",
    "- Do not describe the implementation: no other function or variable, no file path,",
    "  no algorithm, no code.",
    "- Do not mention tests, patches or this request.",
    "- Plain prose: no code block, no diff.",
)


def prompt(given: dict[str, object]) -> str:
    """The prompt for one pull: the rules, then what the rewriter was given."""
    labelled = (
        ("Pull request title:", given["pr_title"]),
        ("Pull request description:", given["pr_body"]),
        ("Repository language:", given.get("language") or "unknown"),
        (
            "The tests that fail before the change and pass after it, the only code the"
            " statement may name:",
            given["test_patch"],
        ),
    )
    parts = [
        *ASKING,
        "",
        *(f"{label}\n{value}" for label, value in labelled),
        "",
        "Write the problem statement now.",
    ]
    return "\n".join(parts) + "\n"


def main(argv: list[str]) -> int:
    here = "examples/statement_rewriter.py"
    command = os.environ.get(MODEL_COMMAND)
    if "--version" in argv:
        print(f"assay-statement-rewriter {VERSION}; model command: {command or 'unset'}")
        return 0
    if not command:
        print(f"{here}: {MODEL_COMMAND} is not set", file=sys.stderr)
        return 2
    try:
        given = json.load(sys.stdin)
        text = prompt(given)
    except ValueError:
        print(f"{here}: the input is not JSON", file=sys.stderr)
        return 2
    except (KeyError, TypeError):
        print(
            f"{here}: the input is not an object with pr_title, pr_body, test_patch and language",
            file=sys.stderr,
        )
        return 2
    done = subprocess.run(
        ["sh", "-c", command], input=text.encode("utf-8"), capture_output=True, check=False
    )
    sys.stdout.buffer.write(done.stdout)
    sys.stderr.buffer.write(done.stderr)
    if done.returncode != 0:
        return done.returncode
    if not done.stdout.strip():
        print(f"{here}: the model command printed nothing", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
