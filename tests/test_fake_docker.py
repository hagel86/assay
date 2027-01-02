"""The scripted fake ``docker`` CLI: each subcommand is answered by its own script,
every call is recorded, a hook runs as a call is answered, and a call past its
script's end — or a command nothing was scripted for — fails loudly, naming itself.
"""

from __future__ import annotations

import json

import pytest

from assay.testing.fake_docker import DIGEST, FakeDocker, inspect_record

OK = (0, "", "")


def test_an_inspect_record_names_the_id_and_the_digest_fields() -> None:
    """The record a fake inspect answers is the JSON docker prints: an object holding
    the ``Id`` and the ``RepoDigests`` keys — nothing else keys on their names."""
    record = json.loads(inspect_record(DIGEST))

    assert isinstance(record, list) and len(record) == 1, record
    assert record[0]["Id"] == DIGEST
    assert record[0]["RepoDigests"] == []


def test_a_default_inspect_answers_a_whole_record_and_nothing_on_stderr() -> None:
    fake = FakeDocker()

    code, stdout, stderr = fake(["docker", "image", "inspect", DIGEST], {}, 1.0)

    assert code == 0 and stderr == ""
    assert json.loads(stdout)[0]["Id"] == DIGEST
    # a bare "docker image" is a command of two words and routes by its own verb
    two = FakeDocker()
    assert two(["docker", "image"], {}, 1.0)[0] == 0


def test_every_subcommand_is_answered_by_its_own_script_in_order() -> None:
    fake = FakeDocker(
        build_results=[OK],
        inspect_results=[(0, inspect_record("sha256:" + "beef" * 16), "")],
        create_results=[OK],
        start_results=[(0, "started", "")],
        commit_results=[(0, "sha256:" + "c0de" * 16, "")],
        rm_results=[OK],
    )
    seen: list[str] = []

    def note(call: object) -> None:
        seen.append("hooked")

    fake._on_call.update({"build": note})

    assert fake(["docker", "build", "--file", "a", "--tag", "t", "."], {}, 1.0) == OK
    assert fake(["docker", "image", "inspect", "x"], {}, 1.0)[0] == 0
    assert fake(["docker", "create", "--name", "n", "img"], {}, 1.0) == OK
    assert fake(["docker", "start", "-a", "n"], {}, 1.0) == (0, "started", "")
    assert fake(["docker", "commit", "n"], {}, 1.0) == (0, "sha256:" + "c0de" * 16, "")
    assert fake(["docker", "rm", "-f", "n"], {}, 1.0) == OK
    assert seen == ["hooked"]
    assert [call.argv[1] for call in fake.calls] == [
        "build",
        "image",
        "create",
        "start",
        "commit",
        "rm",
    ]


@pytest.mark.parametrize(
    "verb",
    ["build", "image", "create", "start", "commit", "rm"],
)
def test_a_call_past_its_script_names_the_call_it_had(verb: str) -> None:
    fake = FakeDocker(
        build_results=[],
        inspect_results=[],
        create_results=[],
        start_results=[],
        commit_results=[],
        rm_results=[],
    )
    argv = {
        "build": ["docker", "build", "--tag", "t", "."],
        "image": ["docker", "image", "inspect", "x"],
        "create": ["docker", "create", "--name", "n", "img"],
        "start": ["docker", "start", "-a", "n"],
        "commit": ["docker", "commit", "n"],
        "rm": ["docker", "rm", "-f", "n"],
    }[verb]

    with pytest.raises(AssertionError, match=verb):
        fake(argv, {}, 1.0)


def test_a_command_that_is_not_a_docker_command_is_refused() -> None:
    fake = FakeDocker()

    with pytest.raises(AssertionError, match="unscripted command"):
        fake(["docker"], {}, 1.0)
    with pytest.raises(AssertionError, match="unscripted command"):
        fake([], {}, 1.0)
    with pytest.raises(AssertionError, match="unscripted command"):
        fake(["docker", "login", "registry.example.net"], {}, 1.0)
