"""The same fake agent on the Docker backend and on the OpenShell backend, on one task (EV21).

For a machine that has both: Docker, the ``openshell`` CLI and a gateway that answers, and an
image pinned by digest with ``python3`` and ``sh`` in it (``ASSAY_TEST_OPENSHELL_IMAGE``, the one
the backend's own real tests take). Nothing here attaches a provider or holds a credential: the
agent asks for a host no policy names, which is refused.

The agent is a shell command that fixes the task and then asks for that host. The judge is the
smoke test's, which reads the tree it is handed, since the stock image has no test runner.

One more test holds on the real gateway what a policy's binary is matched against (5 Dec 2026,
in ``openshell_policy``'s docstring): the executable as the kernel runs it, every link resolved.
It makes one connection to ``example.com`` from the executable an entry names, and one from a
link to it.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import time
from collections.abc import Iterator, Sequence
from dataclasses import replace
from pathlib import Path

import pytest
from test_eval_openshell_run import _PASSED
from test_eval_smoke import _Judge, _repo, _seed

from assay.catalog.records import RecordFilter
from assay.catalog.store import FileCatalog
from assay.docker import subprocess_runner
from assay.eval.config import parse_eval_config
from assay.eval.grader import Grader
from assay.eval.run import run_eval, run_report
from assay.eval.sandbox.docker_backend import DockerBackend
from assay.eval.sandbox.openshell_backend import CliRunner, OpenShellBackend, cli_runner
from assay.eval.sandbox.openshell_image import TaskImages
from assay.eval.sandbox.openshell_inside import denials_in
from assay.eval.sandbox.openshell_policy import FIXTURES, build_policy
from assay.eval.store import EvalStore
from assay.eval.trees import SourceTarget, TreeCache
from assay.eval.types import EvalConfig

pytestmark = pytest.mark.openshell

_IMAGE_ENV = "ASSAY_TEST_OPENSHELL_IMAGE"
# The agent: fix the task, then ask for a host no policy names; whichever way that ends, the
# command ends well. In lower case throughout, and no statement needs a capital: the config
# refuses a command argument of twenty characters and more that has both cases and a digit,
# as looking like a credential, and Python's names do.
_AGENT = (
    'python3 -c "import socket\n'
    "open('/work/app.py', 'w').write('def add(a, b):\\n    return a + b\\n')\n"
    "socket.create_connection(('example.com', 443), timeout=10).close()\"\n"
    " || echo 'could not reach example.com'\n"
)
_ONE_PUBLIC_TASK = "github:org/repo:1"


def _have() -> str:
    """The image to run in, or a skip naming what is missing."""
    image = os.environ.get(_IMAGE_ENV, "")
    if not image or shutil.which("openshell") is None or shutil.which("docker") is None:
        pytest.skip(
            f"needs {_IMAGE_ENV} (digest-pinned, with python3), docker and the openshell CLI"
        )
    # A name pinned by digest and the bare digest name one image; the catalog keeps the bare one.
    return image.split("@")[-1]


def _config(cat_dir: Path, work: Path, backend: str) -> EvalConfig:
    return parse_eval_config(
        {
            "schema_version": 1,
            "catalog": f"file://{cat_dir}",
            "workdir": str(work),
            "epochs": 1,
            "max_parallel": 1,
            "stats": {"seed": 11, "bootstrap": 200, "permutations": 200},
            "budget": {"max_trials": 20, "max_wall_hours": 1},
            "tasks": {"ids": [_ONE_PUBLIC_TASK]},
            "harnesses": {
                "sh": {"adapter": "cli", "command": ["/bin/sh", "-c", _AGENT], "stdin": "none"}
            },
            "arms": [{"id": "fixes", "harness": "sh", "model": "m1"}],
            "sandbox": {"backend": backend},
        }
    )


def _world(tmp_path: Path, image: str) -> tuple[Path, str, TreeCache]:
    """A catalog of the smoke test's tasks in ``image``, the repository, and a tree cache."""
    repo, base_sha, test_patch, gold_patch = _repo(tmp_path)
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir) as cat:
        _seed(cat, base_sha, test_patch, gold_patch)
        for record in cat.list_records(RecordFilter()):
            cat.upsert_record(
                replace(record, environment=replace(record.environment, image_digest=image))
            )
    return cat_dir, repo, TreeCache(tmp_path / "trees", provider_for=lambda _: SourceTarget(repo))


def _shown(config: EvalConfig, run_id: str, *, as_json: bool = False) -> str:
    out = io.StringIO()
    assert run_report(config, run_id, as_json=as_json, stream=out) == 0
    return out.getvalue()


def test_the_same_fake_agent_on_both_backends_leaves_the_same_patch_and_the_same_grade(
    tmp_path: Path,
) -> None:
    image = _have()
    cat_dir, _, trees = _world(tmp_path, image)
    docker = _config(cat_dir, tmp_path / "work-docker", "docker")
    opened = _config(cat_dir, tmp_path / "work-openshell", "openshell")
    findings = tmp_path / "OPENSHELL.md"
    findings.write_text(_PASSED, encoding="utf-8")
    on_docker = run_eval(
        docker, sandbox=DockerBackend(), trees=trees, grader=Grader(_Judge()), workers=1
    )
    assert (on_docker.exit_code, on_docker.status) == (0, "finished"), on_docker.message
    on_openshell = run_eval(
        opened,
        sandbox=OpenShellBackend(cli=cli_runner()),
        trees=trees,
        grader=Grader(_Judge()),
        workers=1,
        findings=findings,
    )
    assert (on_openshell.exit_code, on_openshell.status) == (0, "finished"), on_openshell.message
    assert on_docker.run_id is not None and on_openshell.run_id is not None

    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        (there,) = store.trials(on_docker.run_id)
        (here,) = store.trials(on_openshell.run_id)
        assert there.patch_ref is not None and here.patch_ref is not None
        # Byte for byte the same change, and it is the fix.
        patch = cat.get_blob(there.patch_ref)
        assert patch == cat.get_blob(here.patch_ref)
        assert "return a + b" in patch.decode("utf-8")
        # And judged the same.
        for execution in (there, here):
            assert (execution.outcome, execution.score, execution.f2p_passed) == ("passed", 1, 1)
        # The Docker backend had no route to the host, so nothing was refused at a gateway. The
        # OpenShell sandbox was refused twice over for its one attempt, as the gateway logs it:
        # the name first, then the connection, with the executable that opened it.
        assert there.egress_denied == 0 and here.egress_denied == 2
    assert "egress denials:" not in _shown(docker, on_docker.run_id)
    said = _shown(opened, on_openshell.run_id)
    assert (
        "    example.com:0 policy_dns_ineligible x1\n"
        "    example.com:443 transparent_tcp_policy_denied x1 from /usr/local/bin/python3.12\n"
        in said
    ), said
    (arm,) = json.loads(_shown(opened, on_openshell.run_id, as_json=True))["arms"]
    assert arm["egress_denials"] == [
        {
            "host": "example.com",
            "port": 0,
            "reason": "policy_dns_ineligible",
            "binary": "",
            "count": 1,
        },
        {
            "host": "example.com",
            "port": 443,
            "reason": "transparent_tcp_policy_denied",
            "binary": "/usr/local/bin/python3.12",
            "count": 1,
        },
    ]


# Says whether it reached the host, from the executable the kernel runs it as.
_CONNECT = """\
import socket
try:
    socket.create_connection(("example.com", 443), timeout=10).close()
    print("CONNECTED")
except OSError as error:
    print("REFUSED", error)
"""


def _call(
    cli: CliRunner, argv: Sequence[str], seconds: float = 120.0
) -> tuple[int | None, bytes, bytes]:
    ran = cli(list(argv), stdin=None, timeout=seconds, max_output_bytes=4 << 20)
    return ran.code, ran.stdout, ran.stderr


@contextlib.contextmanager
def _sandbox_under(
    cli: CliRunner, layered: str, scratch: Path, policy_text: str, *, bound: str, name: str
) -> Iterator[str]:
    """A sandbox made from ``layered`` under ``policy_text`` with its entry bound to ``bound``,
    holding what connects; it is deleted after."""
    policy = scratch / f"{name}.yaml"
    policy.write_text(
        policy_text.replace("- path: /opt/harness/bin/agent", f"- path: {bound}"),
        encoding="utf-8",
    )
    made = _call(
        cli,
        [
            "sandbox",
            "create",
            "--from",
            layered,
            "--name",
            name,
            "--detach",
            "--output",
            "json",
            "--policy",
            str(policy),
            "--cpu",
            "1",
            "--memory",
            "512Mi",
            "--no-auto-providers",
            "--approval-mode",
            "manual",
            "--no-git-ignore",
            "--upload",
            f"{scratch / 'harness'}:/opt/harness",
        ],
    )
    assert made[0] == 0, made[2]
    try:
        yield name
    finally:
        _call(cli, ["sandbox", "delete", name])


def _in(cli: CliRunner, name: str, *command: str) -> tuple[int | None, bytes, bytes]:
    """A command run in the sandbox. What it wrote is in its streams, as the backend has it."""
    return _call(
        cli,
        [
            "sandbox",
            "exec",
            "-n",
            name,
            "--no-login-shell",
            "--workdir",
            "/work",
            "--timeout",
            "40",
            "--",
            *command,
        ],
    )


def _log_of(cli: CliRunner, name: str) -> str:
    """The sandbox's log, once it has settled."""
    time.sleep(1.5)
    _, out, err = _call(cli, ["logs", name, "--source", "sandbox", "-n", "100000"])
    return (out + err).decode("utf-8", "replace")


def test_a_policy_entry_lets_through_the_executable_it_names_and_no_link_to_it(
    tmp_path: Path,
) -> None:
    # Measured by hand on 5 Dec 2026 and written into openshell_policy's docstring: OpenShell
    # names the process behind a connection by the executable the kernel runs, every link in
    # its path resolved. One connection to example.com, and no credential anywhere.
    image = _have()
    cli = cli_runner()
    layered = TaskImages(subprocess_runner).with_layer(image)
    (tmp_path / "harness").mkdir()
    (tmp_path / "harness" / "do.py").write_text(_CONNECT, encoding="utf-8")
    policy_text = build_policy(FIXTURES["one-host"]).replace("api.anthropic.com", "example.com")
    link = "/usr/local/bin/python3"

    with _sandbox_under(
        cli, layered, tmp_path, policy_text, bound=link, name="assay-equiv-0"
    ) as name:
        # The executable the kernel runs when the link's name is given.
        _, said, _ = _in(cli, name, "sh", "-c", f"readlink -f {link}")
        real = said.decode("utf-8", "replace").strip()
        assert real != link and real.startswith(f"{link}."), real
        _, out, _ = _in(cli, name, link, "/opt/harness/harness/do.py")
        log = _log_of(cli, name)
    # Bound to the link's own path: refused, and the log names the executable to bind instead.
    assert b"REFUSED" in out, out
    (denial,) = denials_in(log)
    assert (denial.host, denial.port, denial.binary) == ("example.com", 443, real)

    with _sandbox_under(
        cli, layered, tmp_path, policy_text, bound=real, name="assay-equiv-1"
    ) as name:
        _, out, _ = _in(cli, name, link, "/opt/harness/harness/do.py")
        log = _log_of(cli, name)
    assert b"CONNECTED" in out, out
    assert f"ALLOWED {real}(" in log, log
    assert denials_in(log) == ()
