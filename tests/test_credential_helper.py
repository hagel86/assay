"""The git credential helper: the git credential protocol answered from one named
environment variable (COLLECTOR 3, E3). The helper is a process of its own, so every
test here runs ``python -m assay.credential_helper`` as a subprocess with stdin."""

from __future__ import annotations

import os
import subprocess
import sys
import threading

import pytest

TOKEN = "tok-E3pR1vate9f3Qx7LmZ2"  # made up: no real credential has this shape
VAR = "ASSAY_E3_HOST_TOKEN"
USERNAME_VAR = "ASSAY_E3_USERNAME"
HELPER = (sys.executable, "-m", "assay.credential_helper")


def run(
    *args: str, stdin: str = "", env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run the helper with ``args``; ``env`` entries are set on top of a process
    environment with the helper's own variables removed."""
    environment = {
        name: value for name, value in os.environ.items() if name not in (VAR, USERNAME_VAR)
    }
    environment.update(env or {})
    return subprocess.run(
        [*HELPER, *args], input=stdin, capture_output=True, text=True, env=environment, timeout=60
    )


def request(protocol: str = "https", host: str = "github.com") -> str:
    """One git credential request: ``key=value`` lines ended by a blank line."""
    return f"protocol={protocol}\nhost={host}\n\n"


# get


def test_get_answers_the_default_username_and_the_token_for_the_configured_host() -> None:
    done = run(VAR, "--host", "github.com", "get", stdin=request(), env={VAR: TOKEN})

    assert done.returncode == 0
    assert done.stdout == f"username=x-access-token\npassword={TOKEN}\n\n"
    assert done.stderr == ""


def test_get_answers_a_request_that_carries_keys_the_helper_does_not_read() -> None:
    stdin = "protocol=https\nhost=github.com\npath=acme/repo.git\nwwwauth[]=Basic realm=x\n\n"
    done = run(VAR, "--host", "github.com", "get", stdin=stdin, env={VAR: TOKEN})

    assert done.returncode == 0
    assert done.stdout == f"username=x-access-token\npassword={TOKEN}\n\n"


def test_the_host_is_compared_without_case() -> None:
    done = run(VAR, "--host", "GitHub.com", "get", stdin=request(), env={VAR: TOKEN})

    assert done.returncode == 0
    assert f"password={TOKEN}" in done.stdout


def test_a_configured_port_is_answered_only_when_the_asked_host_carries_it() -> None:
    answered = run(
        VAR,
        "--host",
        "ghe.example.com:8443",
        "get",
        stdin=request(host="ghe.example.com:8443"),
        env={VAR: TOKEN},
    )
    refused = run(
        VAR,
        "--host",
        "ghe.example.com:8443",
        "get",
        stdin=request(host="ghe.example.com"),
        env={VAR: TOKEN},
    )

    assert answered.returncode == 0
    assert f"password={TOKEN}" in answered.stdout
    assert refused.returncode != 0
    assert refused.stdout == ""


OTHER_HOSTS = [
    "gitlab.com",  # the unrelated host the original refusal was written against
    "evil.github.com",  # a subdomain: shares the suffix, is not the host
    "github.com.evil.example",  # a suffix: shares the prefix, is not the host
    "github.com:8443",  # the configured host behind a port the wiring never named
    "github.co",  # a prefix of the configured host, one character short of it
]


@pytest.mark.parametrize("host", OTHER_HOSTS)
def test_another_host_is_refused_without_an_answer(host: str) -> None:
    done = run(VAR, "--host", "github.com", "get", stdin=request(host=host), env={VAR: TOKEN})

    assert done.returncode != 0
    assert done.stdout == ""
    assert "not the configured https host" in done.stderr
    assert TOKEN not in done.stderr


def test_a_non_https_request_is_refused_without_an_answer() -> None:
    done = run(VAR, "--host", "github.com", "get", stdin=request(protocol="http"), env={VAR: TOKEN})

    assert done.returncode != 0
    assert done.stdout == ""
    assert "not the configured https host" in done.stderr


def test_a_request_without_a_host_is_refused_without_an_answer() -> None:
    done = run(VAR, "--host", "github.com", "get", stdin="protocol=https\n\n", env={VAR: TOKEN})

    assert done.returncode != 0
    assert done.stdout == ""


def test_a_helper_configured_without_a_host_answers_nothing() -> None:
    # A wiring that forgets the host must fail closed, never answer for every host,
    # and say so: a short note, not a traceback and not silence.
    done = run(VAR, "get", stdin=request(), env={VAR: TOKEN})

    assert done.returncode != 0
    assert done.stdout == ""
    assert "not the configured https host" in done.stderr


# the username


def test_the_username_comes_from_the_named_override_variable() -> None:
    # Bitbucket access tokens authenticate as x-token-auth; GitHub and GHE accept
    # x-access-token, and GitLab accepts any non-empty username with a token.
    done = run(
        VAR,
        "--username-env",
        USERNAME_VAR,
        "--host",
        "github.com",
        "get",
        stdin=request(),
        env={VAR: TOKEN, USERNAME_VAR: "x-token-auth"},
    )

    assert done.returncode == 0
    assert done.stdout == f"username=x-token-auth\npassword={TOKEN}\n\n"


def test_a_missing_username_override_names_that_variable_and_answers_nothing() -> None:
    done = run(
        VAR,
        "--username-env",
        USERNAME_VAR,
        "--host",
        "github.com",
        "get",
        stdin=request(),
        env={VAR: TOKEN},
    )

    assert done.returncode != 0
    assert done.stdout == ""
    assert USERNAME_VAR in done.stderr
    assert TOKEN not in done.stderr


# a missing or empty variable


def test_a_missing_variable_answers_nothing_names_the_variable_and_exits_non_zero() -> None:
    done = run(VAR, "--host", "github.com", "get", stdin=request())

    assert done.returncode != 0
    assert done.stdout == ""
    assert VAR in done.stderr
    assert TOKEN not in done.stderr


def test_an_empty_variable_is_a_missing_one() -> None:
    done = run(VAR, "--host", "github.com", "get", stdin=request(), env={VAR: ""})

    assert done.returncode != 0
    assert done.stdout == ""
    assert VAR in done.stderr


# store and erase


@pytest.mark.parametrize("verb", ["store", "erase"])
def test_store_and_erase_accept_the_request_and_do_nothing(verb: str) -> None:
    done = run(VAR, "--host", "github.com", verb, stdin=request(), env={VAR: TOKEN})

    assert done.returncode == 0
    assert done.stdout == ""
    assert done.stderr == ""


@pytest.mark.parametrize("verb", ["store", "erase"])
def test_store_and_erase_run_even_when_the_variable_is_missing(verb: str) -> None:
    done = run(VAR, "--host", "github.com", verb, stdin=request())

    assert done.returncode == 0
    assert done.stdout == ""


# the whole request is consumed


def test_store_reads_the_whole_request_however_large() -> None:
    # git writes the whole request before it waits; a helper that stops reading early
    # would leave a big request stuck in the pipe and break the store call.
    proc = subprocess.Popen(
        [*HELPER, VAR, "--host", "github.com", "store"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    payload = b"capability[]=continue\n" * 40_000  # ~0.6 MB, far past the 64 KiB pipe buffer
    outcome: list[int] = []

    def feed() -> None:
        stdin = proc.stdin
        assert stdin is not None
        try:
            stdin.write(payload)
            stdin.close()
            outcome.append(len(payload))
        except BrokenPipeError:
            outcome.append(-1)

    thread = threading.Thread(target=feed)
    thread.start()
    thread.join(timeout=10)

    assert outcome == [len(payload)]  # the write completed: the helper read everything
    assert proc.wait(timeout=30) == 0
    stdout = proc.stdout
    assert stdout is not None and stdout.read() == b""


# usage


def test_an_invocation_without_a_verb_is_a_usage_error() -> None:
    done = run(VAR, "--host", "github.com", stdin=request(), env={VAR: TOKEN})

    assert done.returncode != 0
    assert done.stdout == ""


def test_an_invocation_with_an_unknown_verb_is_a_usage_error() -> None:
    done = run(VAR, "--host", "github.com", "fill", stdin=request(), env={VAR: TOKEN})

    assert done.returncode != 0
    assert done.stdout == ""
