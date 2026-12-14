"""The clone a run keeps of a source between runs.

A source reached over a transport is cloned whole by the first run that has a candidate to
build, and every later run finds that clone and fetches into it. Where the clone is kept
(:func:`clone_cache_dir`), how long it lives (:func:`forget_stale_clone_caches`) and how it
is brought up to date or made again (:func:`clone_up_to_date`) are here; the git calls go
through :mod:`assay.git`.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shutil
import stat
import tempfile
import time
from datetime import timedelta
from pathlib import Path

from assay import git

_CLONE_CACHES = "assay-collect-cache"  # this account's directory of clone caches, by its number
_A_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")  # an id that is a name a directory can have


def clone_cache_root(catalog_root: Path) -> Path | None:
    """Where the clone caches of the catalog at ``catalog_root`` live, or ``None`` where no
    directory of the run's own can be had.

    Under the system's temporary directory, which other accounts may read in and write in:
    a directory of this account's clone caches, named for the account, and one of the
    catalog's own inside it. Each is made where it is not there, with no access for any
    other account, as a run's scratch directory is, and is not used where what stands in
    its place is not a directory of this account's: a link, a file, another account's. The
    catalog's directory lies beside the run's scratch directory, so that a candidate's
    clone of a cache links the cache's objects instead of copying them, and is named by a
    digest of the catalog's location, so that two catalogs keep nothing of each other's: a
    run holds its catalog's lease, and so is alone in its caches."""
    key = hashlib.sha256(str(Path(catalog_root).resolve()).encode("utf-8")).hexdigest()[:16]
    where = Path(tempfile.gettempdir())
    for name in (f"{_CLONE_CACHES}-{os.getuid()}", key):
        where = where / name
        try:
            os.mkdir(where, 0o700)
            continue
        except FileExistsError:
            pass
        except OSError:
            return None
        try:
            found = where.lstat()
        except OSError:
            return None
        if not stat.S_ISDIR(found.st_mode) or found.st_uid != os.getuid():
            return None  # a link, a file, or another account's
    return where


def clone_cache_dir(catalog_root: Path, source_id: str) -> Path | None:
    """The clone cache of the source ``source_id`` under its catalog's directory of caches
    (``None`` where there is none to keep it in): named for the source where its id is a
    name a directory can have, and by a digest of the id where it is not."""
    root = clone_cache_root(catalog_root)
    if root is None:
        return None
    if _A_NAME.fullmatch(source_id):
        name = source_id
    else:
        name = hashlib.sha256(source_id.encode("utf-8")).hexdigest()
    return root / name


def forget_stale_clone_caches(catalog_root: Path, retention: timedelta) -> None:
    """Remove every clone cache of the catalog at ``catalog_root`` that no run has reached for
    longer than ``retention``. A run dates the clone of each source it reaches, whether or
    not it had a candidate, so what goes is what no run has wanted for that long. A directory
    that cannot be looked into is left as it is: nothing in it is removed, and nothing fails."""
    root = clone_cache_root(catalog_root)
    if root is None:
        return
    cutoff = time.time() - retention.total_seconds()
    with contextlib.suppress(OSError):
        for kept in root.iterdir():
            if kept.is_dir() and not kept.is_symlink() and kept.stat().st_mtime <= cutoff:
                shutil.rmtree(kept, ignore_errors=True)


def is_a_path(url: str) -> bool:
    """Whether ``url`` names a directory on this machine rather than a remote: no scheme,
    and no host before the first slash. Git clones from such a URL by linking the remote's
    objects instead of taking them."""
    return git._SCHEME.match(url) is None and re.match(r"[^/]*:", url) is None


def _lent(url: str, credential_env: str | None) -> dict[str, str]:
    """The environment entries that lend one call the credential for ``url``, as a clone is
    lent it (:func:`assay.git.clone`): the helper for the URL's host, and — when the
    variable ``credential_env`` names is set — its value for that call alone. The variable's
    name is remembered where a clone remembers it, so that every other git call runs
    without it."""
    extra_env = git.credential_config(url, credential_env) or {}
    if credential_env is not None:
        git._CREDENTIAL_ENVS.add(credential_env)
        value = os.environ.get(credential_env)
        if value is not None:
            extra_env[credential_env] = value
    return extra_env


def _configure(extra_env: dict[str, str], key: str, value: str) -> None:
    """Give ``extra_env`` one more configuration entry for git to read from its environment:
    ``GIT_CONFIG_COUNT`` of them, each a ``GIT_CONFIG_KEY_<n>`` with its ``GIT_CONFIG_VALUE_<n>``,
    after those it holds already (a credential helper's)."""
    at = int(extra_env.get("GIT_CONFIG_COUNT", "0"))
    extra_env["GIT_CONFIG_COUNT"] = str(at + 1)
    extra_env[f"GIT_CONFIG_KEY_{at}"] = key
    extra_env[f"GIT_CONFIG_VALUE_{at}"] = value


def fetch(url: str, repo: Path, *, credential_env: str | None = None) -> None:
    """Bring the clone at ``repo``, made of ``url``, up to date with what ``url`` has: every
    branch of the remote as a fresh clone would see it, and no branch the remote no longer
    has. The maintenance a fetch would leave to git to do in the background is done before
    this returns, so that nothing of the clone changes while candidates clone from it.

    ``credential_env`` is lent to this one call as it is to a clone (:func:`assay.git.clone`)."""
    extra_env = _lent(url, credential_env)
    _configure(extra_env, "gc.autoDetach", "false")
    git._must(["-C", str(repo), "fetch", "--quiet", "--prune", "origin"], extra_env=extra_env)


def remote_url(repo: Path) -> str | None:
    """The URL the clone at ``repo`` was made of, as its ``origin`` names it; ``None`` where
    the repository is none git can read, or names no such remote."""
    done = git._run(["-C", str(repo), "remote", "get-url", "origin"])
    return done.stdout.strip() if done.returncode == 0 else None


def whole(repo: Path) -> bool:
    """Whether the repository at ``repo`` is whole: one git can read, in which every object
    it names is there and reads as it was written (``git fsck``, every object verified)."""
    return git._run(["-C", str(repo), "fsck", "--no-dangling"]).returncode == 0


def clone_up_to_date(url: str, dest: Path, *, credential_env: str | None = None) -> None:
    """``dest`` is a clone of ``url`` holding everything ``url`` has.

    A whole clone of ``url`` that is at ``dest`` already is fetched into. Anything else
    there — no clone, one that is broken, one made of another repository, a file, a link —
    is made over: removed, a link without being followed, and ``url`` cloned as
    :func:`assay.git.clone` clones it. A clone is checked before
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
    git.clone(url, dest, credential_env=credential_env)
