"""What the gateway's container is handed to run with (EV14b, option B).

The gateway's container runs a stock Python image, which has none of what the harness is
installed with. It needs nothing beyond the standard library, this package, and the
third-party packages this package's config loader imports. That is what it is given:
copied in as source with ``docker cp``, into one directory that ``PYTHONPATH`` names.

Compiled files are left out. They are built for the harness's host, not for the container,
and nothing here needs them.
"""

from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path

import assay
from assay.eval.gateway import GatewayError

# The directory the payload makes, which `docker cp` puts at the container's root.
PAYLOAD_DIR = "assay-lib"
# What importing the gateway's entry point needs from outside this package and the standard
# library. `tests/test_eval_gateway_payload.py` asks a fresh interpreter what that really
# is, and fails when it is anything else.
THIRD_PARTY_IMPORTS = ("yaml",)
_SOURCE_ONLY = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", "*.so", "*.pyd")


def stage_gateway_payload(destination: Path) -> Path:
    """Copy what the gateway's container runs on into ``destination``; the directory to copy.

    The directory is named for ``docker cp``: copied into a container's root, it lands
    there under its own name, and ``PYTHONPATH`` in the container names that.
    """
    where = assay.__file__
    if where is None:
        raise GatewayError("cannot find this package's files for the gateway's payload")
    payload = destination / PAYLOAD_DIR
    shutil.copytree(Path(where).parent, payload / "assay", ignore=_SOURCE_ONLY)
    for name in THIRD_PARTY_IMPORTS:
        spec = importlib.util.find_spec(name)
        if spec is None:
            raise GatewayError(f"cannot find {name!r}, which the gateway imports")
        if spec.submodule_search_locations:
            shutil.copytree(
                Path(spec.submodule_search_locations[0]), payload / name, ignore=_SOURCE_ONLY
            )
        elif spec.origin and spec.origin != "built-in":
            shutil.copy2(spec.origin, payload / f"{name}.py")
        else:
            raise GatewayError(f"{name!r}, which the gateway imports, has no files to copy")
    return payload
