"""Git operations on a repository checkout (COLLECTOR 5.2).

Each function shells out to the ``git`` CLI over ``subprocess.Popen`` with an argv list (never a
shell), git running as the leader of its own session so any error while waiting — a timeout or an
interrupt, which propagates instead of being swallowed — kills it together with every process it
started, the wait after that kill bounded so a process that escaped the group cannot hold the call
open, ``communicate`` under a positive timeout, and an environment that
strips inherited repository-location variables (so ``GIT_DIR`` and friends in the caller's
environment cannot redirect the command to another repository), inherited transport overrides
(``GIT_SSH_COMMAND``, ``GIT_SSH``, ``GIT_PROXY_COMMAND``, so no caller-chosen transport command
or proxy runs), the inherited proxy variables (``HTTP_PROXY`` and friends in both
cases, so no operator's proxy hop sees a credential), the inherited verification
bypasses, askpass programs and curl logging (``GIT_SSL_NO_VERIFY``, ``GIT_ASKPASS``,
``SSH_ASKPASS``, ``GIT_CURL_VERBOSE``) and every inherited trace switch
(``GIT_TRACE*`` — a trace can carry the credential into stderr), forcing
``GIT_TRACE_REDACT=1`` even over ``extra_env``, and every inherited
configuration variable (``GIT_CONFIG_*``), pins the global and system configuration to
``/dev/null`` and disables terminal prompts, so no configuration from outside the
repository — ``hooksPath``, ``fsmonitor``, templates, ... — reaches a command; only the
transports Assay uses are allowed. Output is captured as bytes and decoded as strict UTF-8;
output that is not UTF-8 is a :class:`GitError`, never half-decoded text. A failed command
raises :class:`GitError` carrying the subcommand, the exit code and git's stderr;
:func:`apply_check` reports failure as a return value instead. :func:`clone` refuses
remote-helper URLs before git runs, and for a private clone (:func:`clone` with
``credential_env``) lends the call the credential helper of
:mod:`assay.credential_helper`, configured through the same neutral environment; the
token reaches git only through its environment, never an argument, and only that one
call's, a clone's or a fetch into a kept clone — the variable's name is remembered and
every other git call runs without it.
"""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

_SHA = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_REMOTE_HELPER = re.compile(r"[A-Za-z0-9+.-]+::")
_ALLOWED_TRANSPORTS = "file:git:http:https:ssh"
_TIMEOUT_SECONDS = 600.0
_KILL_WAIT_SECONDS = 5.0
_REPO_LOCATION_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
)
_TRANSPORT_VARS = (
    "GIT_SSH_COMMAND",
    "GIT_SSH",
    "GIT_PROXY_COMMAND",
)
_PROXY_VARS = (
    # An inherited proxy hop would see every credential git sends; a proxy is a
    # deliberate choice, passed in extra_env, never an accident of the environment.
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)
_UNTRUSTED_VARS = (
    # An inherited verify bypass would send every credential git handles to a peer it
    # was told not to verify, an inherited askpass would answer for a host the helper
    # refused, and inherited curl logging would fold the credentials into stderr that
    # a GitError quotes; like a proxy, each is a deliberate choice in extra_env.
    "GIT_SSL_NO_VERIFY",
    "GIT_ASKPASS",
    "SSH_ASKPASS",
    "GIT_CURL_VERBOSE",
)
# Token variables a private clone has lent (``clone``'s ``credential_env``): stripped
# from the inherited environment of every git call, the clone's included — its own
# value is handed to that one call explicitly, so only the clone's helper answers.
_CREDENTIAL_ENVS: set[str] = set()


class GitError(Exception):
    """A git command failed."""

    def __init__(self, message: str, returncode: int = 1, stderr: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


def _environment(extra_env: dict[str, str] | None) -> dict[str, str]:
    """The environment for a git call: the inherited one without repository-location variables,
    transport overrides (``GIT_SSH_COMMAND``, ``GIT_SSH``, ``GIT_PROXY_COMMAND`` — inherited, they
    name whatever command git runs for its transport), configuration variables
    (``GIT_CONFIG_*``), verification bypasses and askpass programs (``GIT_SSL_NO_VERIFY``,
    ``GIT_ASKPASS``, ``SSH_ASKPASS``, ``GIT_CURL_VERBOSE``) or trace switches (every name
    starting ``GIT_TRACE``), the global and system configuration pinned to ``/dev/null``,
    terminal prompts disabled, only the transports Assay uses allowed, ``extra_env`` applied
    last, and ``GIT_TRACE_REDACT=1`` forced even over ``extra_env`` — trace output is quoted
    into error messages, so it is safe only with redaction on."""
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in _REPO_LOCATION_VARS
        and name not in _TRANSPORT_VARS
        and name not in _PROXY_VARS
        and name not in _UNTRUSTED_VARS
        and name not in _CREDENTIAL_ENVS
        and not name.startswith("GIT_TRACE")
        and not name.startswith("GIT_CONFIG_")
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_SYSTEM"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_ALLOW_PROTOCOL"] = _ALLOWED_TRANSPORTS
    if extra_env is not None:
        env.update(extra_env)
    env["GIT_TRACE_REDACT"] = "1"
    return env


def _spawn(
    args: Sequence[str], *, stdin: str | None = None, extra_env: dict[str, str] | None = None
) -> tuple[bytes, bytes, int]:
    """Run ``git`` with ``args`` (the words after the leading ``git``) and return its raw
    standard output, standard error and exit code, each stream captured in full."""
    input_bytes = stdin.encode() if stdin is not None else None
    with subprocess.Popen(
        ["git", *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_environment(extra_env),
        start_new_session=True,
    ) as proc:
        try:
            stdout_bytes, stderr_bytes = proc.communicate(input_bytes, timeout=_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                # A process that escaped the group may hold the pipes open; wait bounded.
                proc.communicate(timeout=_KILL_WAIT_SECONDS)
            raise GitError(
                f"git {_subcommand(args)} timed out after {_TIMEOUT_SECONDS:g}s", 124, ""
            ) from None
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=_KILL_WAIT_SECONDS)
            if proc.poll() is None:  # the group kill missed git itself: kill it directly
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            raise
    return stdout_bytes, stderr_bytes, proc.returncode


def _run(
    args: Sequence[str], *, stdin: str | None = None, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``git`` with ``args`` and capture its output, decoded as strict UTF-8."""
    stdout_bytes, stderr_bytes, returncode = _spawn(args, stdin=stdin, extra_env=extra_env)
    try:
        stdout = stdout_bytes.decode("utf-8")
        stderr = stderr_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise GitError(
            f"git {_subcommand(args)} produced output that is not UTF-8", returncode, ""
        ) from None
    return subprocess.CompletedProcess(["git", *args], returncode, stdout, stderr)


def _run_bytes(args: Sequence[str], *, extra_env: dict[str, str] | None = None) -> bytes:
    """Run ``git`` and return its raw standard output: the one path for output that is not
    text and must not be decoded. A non-zero exit raises :class:`GitError`."""
    stdout_bytes, stderr_bytes, returncode = _spawn(args, extra_env=extra_env)
    if returncode != 0:
        stderr = stderr_bytes.decode("utf-8", "replace").strip()
        raise GitError(
            f"git {_subcommand(args)} failed (exit {returncode}): {stderr}", returncode, stderr
        )
    return stdout_bytes


def _subcommand(args: Sequence[str]) -> str:
    """The subcommand in ``args``, skipping options and the word that follows ``-C`` or ``-c``:
    the repository path, or a configuration entry given as ``name=value``."""
    words = iter(args)
    for word in words:
        if word in ("-C", "-c"):
            next(words, None)
        elif not word.startswith("-"):
            return word
    return "git"


def _must(
    args: Sequence[str], *, stdin: str | None = None, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``git`` and raise :class:`GitError` if it exits non-zero."""
    done = _run(args, stdin=stdin, extra_env=extra_env)
    if done.returncode != 0:
        stderr = (done.stderr or "").strip()
        raise GitError(
            f"git {_subcommand(args)} failed (exit {done.returncode}): {stderr}",
            done.returncode,
            stderr,
        )
    return done


def _check_url(url: str) -> None:
    """Refuse a ``clone`` URL that names a remote helper (``ext::``, ``fd::``, any ``name::``),
    carries a query string, a fragment or credentials, or — over ``http``/``https`` — names an
    empty host (``file:///x`` keeps its empty host; a local path names no host by design).
    Userinfo is only allowed as the bare user ``git`` over ``ssh`` or ``git+ssh``. The error
    says nothing about the URL."""
    if _REMOTE_HELPER.match(url):  # a remote helper runs an arbitrary command; refuse it first
        raise ValueError(
            "refusing to clone: the URL names a remote helper;"
            " only the file, git, http, https and ssh transports are allowed"
        )
    message = (
        "refusing to clone: the URL carries credentials or a query string;"
        " only the bare user 'git' is allowed"
    )
    if "?" in url or "#" in url:
        raise ValueError(message)
    scheme = _SCHEME.match(url)
    if scheme is not None:  # scheme URL: https://host/... — scp-like and paths fall through
        netloc = url.split("://", 1)[1].split("/", 1)[0]
        if (
            scheme.group(0)[:-3].lower() in ("http", "https")
            # an empty host: bare, userinfo-only, or a port with nothing before it
            and netloc.rpartition("@")[2].split(":")[0] == ""
        ):
            raise ValueError("refusing to clone: the URL names no host to clone from")
        if "@" in netloc and not (
            scheme.group(0)[:-3].lower() in ("ssh", "git+ssh")
            and netloc.rpartition("@")[0] == "git"
        ):
            raise ValueError(message)
    elif re.match(r"[^/]*:", url):  # scp-like: a colon before any slash
        if "@" in url and not re.fullmatch(r"git@[^@:/]+:[^@]*", url):
            raise ValueError(message)


def credential_config(url: str, credential_env: str | None) -> dict[str, str] | None:
    """The environment entries that lend one git call the credential helper for ``url``.

    ``credential.helper`` is set to a command line that runs
    ``<sys.executable> -m assay.credential_helper <VAR> --host <host>`` — the variable's
    *name* and the URL's host, never a value. The token itself reaches the helper only
    through the environment git passes on to it, so it appears in no argument vector.
    ``None`` when no helper is wanted (``credential_env=None``). A URL without a
    ``scheme://`` host — a local path, an scp-like address — raises ``ValueError``: the
    helper has no host to answer for, and dropping the credentials silently would fail
    the clone anyway. The error quotes nothing from the URL.
    """
    if credential_env is None:
        return None
    host = _url_host(url)
    command = " ".join(
        shlex.quote(word)
        for word in (
            sys.executable,
            "-m",
            "assay.credential_helper",
            credential_env,
            "--host",
            host,
        )
    )
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "credential.helper",
        "GIT_CONFIG_VALUE_0": f"!{command}",
    }


def _url_host(url: str) -> str:
    """The host of a ``scheme://`` URL without any userinfo; ``ValueError`` for a URL with
    no scheme or no host, quoting nothing from the URL."""
    if _SCHEME.match(url) is None:
        raise ValueError(
            "refusing to clone: the URL names no host to answer credentials for;"
            " only scheme:// URLs can carry a credential helper"
        )
    host = url.split("://", 1)[1].split("/", 1)[0].rpartition("@")[2]
    if not host:
        raise ValueError(
            "refusing to clone: the URL names no host to answer credentials for;"
            " only scheme:// URLs can carry a credential helper"
        )
    return host


def is_a_path(url: str) -> bool:
    """Whether ``url`` names a directory on this machine rather than a remote: no scheme,
    and no host before the first slash. Git clones from such a URL by linking the remote's
    objects instead of taking them."""
    return _SCHEME.match(url) is None and re.match(r"[^/]*:", url) is None


def _lent(url: str, credential_env: str | None) -> dict[str, str]:
    """The environment entries that lend one call the credential for ``url``:
    :func:`credential_config`'s helper, and — when the variable ``credential_env`` names is
    set — its value for that call alone. The variable's name is remembered so that
    :func:`_environment` strips it from every git call's inherited environment, this one
    included (only the call's extra_env carries it again)."""
    extra_env = credential_config(url, credential_env) or {}
    if credential_env is not None:
        _CREDENTIAL_ENVS.add(credential_env)
        value = os.environ.get(credential_env)
        if value is not None:
            extra_env[credential_env] = value
    return extra_env


def clone(url: str, dest: Path, *, credential_env: str | None = None) -> None:
    """Clone ``url`` into ``dest`` with its full history; refuse URLs that name a remote helper
    or carry credentials or a query string (only the bare user ``git`` is allowed) — helpers run
    arbitrary commands and credentials are injected separately.

    ``credential_env`` names the environment variable holding the token for a private
    clone: for that one call, git is configured (through the neutral environment) to ask
    :func:`credential_config`'s helper, which answers from that variable — the variable's
    value is handed to the clone call itself explicitly, and its name is remembered so
    :func:`_environment` strips it from every git call's inherited environment, this one
    included (only the clone's extra_env carries it again). A later checkout, apply or
    export never inherits the token. The clone URL itself never carries the token."""
    _check_url(url)
    _must(["clone", "--quiet", "--", url, str(dest)], extra_env=_lent(url, credential_env))


def fetch(url: str, repo: Path, *, credential_env: str | None = None) -> None:
    """Bring the clone at ``repo``, made of ``url``, up to date with what ``url`` has: every
    branch of the remote as a fresh clone would see it, and no branch the remote no longer
    has. The maintenance a fetch would leave to git to do in the background is done before
    this returns, so that nothing of the clone changes while candidates clone from it.

    ``credential_env`` is lent to this one call as it is to a clone (:func:`clone`)."""
    _must(
        ["-c", "gc.autoDetach=false", "-C", str(repo), "fetch", "--quiet", "--prune", "origin"],
        extra_env=_lent(url, credential_env),
    )


def remote_url(repo: Path) -> str | None:
    """The URL the clone at ``repo`` was made of, as its ``origin`` names it; ``None`` where
    the repository is none git can read, or names no such remote."""
    done = _run(["-C", str(repo), "remote", "get-url", "origin"])
    return done.stdout.strip() if done.returncode == 0 else None


def whole(repo: Path) -> bool:
    """Whether the repository at ``repo`` is whole: one git can read, in which every object
    it names is there and reads as it was written (``git fsck``, every object verified)."""
    return _run(["-C", str(repo), "fsck", "--no-dangling"]).returncode == 0


def clone_up_to_date(url: str, dest: Path, *, credential_env: str | None = None) -> None:
    """``dest`` is a clone of ``url`` holding everything ``url`` has.

    A whole clone of ``url`` that is at ``dest`` already is fetched into. Anything else
    there — no clone, one that is broken, one made of another repository, a file, a link —
    is made over: removed, a link without being followed, and ``url`` cloned as
    :func:`clone` clones it. A clone is checked before
    it is fetched into, since a fetch reads only what is new: it would leave broken what is
    kept, and bring nothing of another repository. ``credential_env`` is lent to the one
    call made."""
    if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
        dest.unlink()  # a link is removed and never followed; a file is made over too
    elif dest.is_dir():
        if remote_url(dest) == url and whole(dest):
            fetch(url, dest, credential_env=credential_env)
            return
        shutil.rmtree(dest, ignore_errors=True)
    clone(url, dest, credential_env=credential_env)


def checkout(repo: Path, sha: str) -> None:
    """Detach ``repo``'s HEAD at the commit ``sha``, rejecting anything that is not a SHA."""
    if not _SHA.fullmatch(sha):
        raise ValueError(f"{sha!r} is not a commit id: expected 40 or 64 hexadecimal characters")
    _must(["-C", str(repo), "checkout", "--quiet", "--detach", sha])


def apply_check(repo: Path, patch: str) -> tuple[bool, str]:
    """Could ``patch`` be applied to ``repo``? ``(False, git's stderr)`` when it could not."""
    done = _run(["-C", str(repo), "apply", "--check", "-"], stdin=patch)
    if done.returncode != 0:
        return False, (done.stderr or "").strip()
    return True, ""


def apply(repo: Path, patch: str) -> None:
    """Apply ``patch`` to ``repo``'s work tree without staging or committing anything."""
    _must(["-C", str(repo), "apply", "-"], stdin=patch)


def export_tree(repo: Path, dest: Path) -> None:
    """Write the tree committed at ``repo``'s HEAD into ``dest``, without ``.git``.

    The export honours no ``export-ignore`` attribute (unlike ``git archive``) and uses a
    throw-away index outside the repository, so untracked files, uncommitted changes, and the
    repository's own index and work tree are left exactly as they are.
    """
    if dest.is_dir() and any(dest.iterdir()):
        raise FileExistsError(f"{dest} is not empty; refusing to export a tree into it")
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        extra_env = {"GIT_INDEX_FILE": f"{tmp}/index"}
        _must(["-C", str(repo), "read-tree", "HEAD"], extra_env=extra_env)
        _must(
            ["-C", str(repo), "checkout-index", "--all", f"--prefix={dest.resolve()}/"],
            extra_env=extra_env,
        )


def export_history(repo: Path, dest: Path, base_commit: str, *, depth: int = 1) -> None:
    """Build in ``dest`` a git repository whose history stops at ``base_commit`` (E6).

    The snapshot for a harness under test that needs git: ``HEAD`` is the base commit,
    detached, and the working tree is exactly the tree committed there, index clean.
    The base commit object is copied verbatim — tree, message, author and committer
    are kept, nothing is normalised. No commit after ``base_commit`` is reachable and
    none of its objects exists (``depth`` — default 1 — bounds how many ancestors
    below the base the history carries); there are no remotes, no remote
    configuration, no branches, no tags, no reflog, no stash, no hooks, and no
    configuration from the source repository or the host. A base that is not a commit
    of ``repo`` — unknown, or another object's id — is refused before anything is
    built, as is a ``dest`` that already holds files; ``dest`` is created with
    missing parents.
    """
    if not _SHA.fullmatch(base_commit):
        raise ValueError(
            f"{base_commit!r} is not a commit id: expected 40 or 64 hexadecimal characters"
        )
    if depth < 1:
        raise ValueError(f"{depth!r} is not a depth: expected at least 1 commit")
    if dest.is_dir() and any(dest.iterdir()):
        raise FileExistsError(f"{dest} is not empty; refusing to export a history into it")
    _must(["-C", str(repo), "cat-file", "-e", f"{base_commit}^{{commit}}"])
    # A minimal repository: ``--template=`` copies no hooks (not even samples) and no
    # information files, so nothing of the host's surroundings arrives by construction.
    dest.mkdir(parents=True, exist_ok=True)
    _must(["init", "--quiet", "--template=", str(dest)])
    # The history window, fetched by commit id over the local path — never the network.
    # With ``--depth`` the shallow cut lands ``depth`` commits below the base, so no
    # commit after the base is ever fetched and none of its objects is transferred.
    # upload-pack answers a raw commit id only when allowed to; the flag travels the
    # same ``GIT_CONFIG_COUNT`` mechanism as a credential helper, inside this call's
    # own hardened environment.
    _must(
        ["-C", str(dest), "fetch", "--quiet", f"--depth={depth}", str(repo), base_commit],
        extra_env={
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "uploadpack.allowAnySHA1InWant",
            "GIT_CONFIG_VALUE_0": "true",
        },
    )
    checkout(dest, base_commit)
    git_dir = dest / ".git"
    (git_dir / "FETCH_HEAD").unlink(missing_ok=True)  # the fetch's want list: not a ref, but a root
    shutil.rmtree(git_dir / "logs", ignore_errors=True)  # the reflog records the checkout
    shutil.rmtree(git_dir / "hooks", ignore_errors=True)  # --template= leaves none; defence
    # Whatever was fetched and is not reachable — there is none in the flow above, this
    # is the guarantee, not the repair — is gone once this returns.
    _must(["-C", str(dest), "gc", "--prune=now", "--quiet"])


def tree_mismatch(repo: Path, commit: str) -> str:
    """How ``repo``'s work tree differs from ``commit``'s tree, or ``""`` when it does not.

    The work-tree tree is built in a throw-away index outside the repository: it starts from
    ``HEAD`` (so submodule gitlinks and every other tracked entry are kept) and is then updated
    with ``git add --all --force`` (tracked, untracked and gitignored files alike, never
    ``.git``), so the repository's own index and work tree are left exactly as they are. A
    mismatch is the raw ``git diff-tree`` output: one line per differing path, each ending
    ``\\t<path>``.
    """
    if not _SHA.fullmatch(commit):
        raise ValueError(f"{commit!r} is not a commit id: expected 40 or 64 hexadecimal characters")
    with tempfile.TemporaryDirectory() as tmp:
        extra_env = {"GIT_INDEX_FILE": f"{tmp}/index"}
        _must(["-C", str(repo), "read-tree", "HEAD"], extra_env=extra_env)
        _must(["-C", str(repo), "add", "--all", "--force", "."], extra_env=extra_env)
        work_tree = _must(["-C", str(repo), "write-tree"], extra_env=extra_env).stdout.strip()
    return _must(
        ["-C", str(repo), "diff-tree", "-r", "--no-renames", work_tree, f"{commit}^{{tree}}"]
    ).stdout


@dataclass(frozen=True)
class TreeEntry:
    """One entry of a commit's tree, as ``git ls-tree -l`` reports it.

    ``mode`` is git's octal spelling — ``100644``, ``100755``, ``120000`` for a symlink,
    ``160000`` for a submodule — ``kind`` the object type (``blob``, ``commit``, ``tree``),
    and ``size`` the entry's byte count, None where git reports a dash instead (a non-blob).
    """

    mode: str
    kind: str
    sha: str
    size: int | None


def entry_at(repo: Path, commit: str, path: str) -> TreeEntry | None:
    """The tree entry ``path`` holds at ``commit``, or None when it holds none.

    The entry's ``sha`` names the object: a blob's bytes come back from :func:`blob_bytes`.
    A submodule entry is ``kind="commit"`` with mode ``160000``; a symlink is a blob with
    mode ``120000`` whose bytes are the link target.
    """
    if not _SHA.fullmatch(commit):
        raise ValueError(f"{commit!r} is not a commit id: expected 40 or 64 hexadecimal characters")
    # ``-z`` keeps every path verbatim on its NUL-terminated record; ``-l`` adds the byte
    # size (a dash for a non-blob), so the caller can size-cap a blob before reading it.
    listed = _must(["-C", str(repo), "ls-tree", "-z", "-l", commit, "--", path]).stdout
    record = listed.split("\0")[0]
    if not record:
        return None
    meta = record.split("\t", 1)[0].split()
    mode, kind, sha, size = meta[0], meta[1], meta[2], meta[3]
    return TreeEntry(mode, kind, sha, None if size == "-" else int(size))


def blob_bytes(repo: Path, sha: str) -> bytes:
    """The bytes of the blob object ``sha``, raw: binary content is not decoded as text."""
    if not _SHA.fullmatch(sha):
        raise ValueError(f"{sha!r} is not an object id: expected 40 or 64 hexadecimal characters")
    return _run_bytes(["-C", str(repo), "cat-file", "blob", sha])
