"""Acceptance tests for EV6a: SandboxBackend, FakeBackend, contract check, bundle digest."""

from __future__ import annotations

import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar

import pytest

from assay.config.errors import ConfigError
from assay.eval.sandbox.base import (
    CredentialBinding,
    EgressDenial,
    EgressRule,
    ExecResult,
    SandboxError,
    SandboxHandle,
    SandboxLimits,
    SandboxSpec,
    bundle_digest,
    check_backend_contract,
)
from assay.eval.sandbox.registry import backend_for
from assay.eval.types import BudgetSpec, EvalConfig
from assay.testing.fake_sandbox import FakeBackend, FakeExecStep, FakeHandle

_DIGEST = "sha256:" + "a" * 64
_LIMITS = SandboxLimits(cpus=2.0, memory_mb=4096, pids=512, tmp_mb=512, max_tree_mb=500)


def _spec(work: Path, **overrides: object) -> SandboxSpec:
    kwargs: dict[str, object] = {
        "name": "trial-1",
        "image": _DIGEST,
        "work_tree": work,
        "input_files": {},
        "bundle": None,
        "env": {},
        "limits": _LIMITS,
        "egress": (),
        "credentials": (),
    }
    kwargs.update(overrides)
    return SandboxSpec(**kwargs)  # type: ignore[arg-type]


def _ok_result(stdout: str = "ok") -> ExecResult:
    return ExecResult(
        exit_code=0, timed_out=False, stdout=stdout, stderr="", truncated=False, wall_seconds=0.5
    )


def test_fake_backend_exec_edits_copy_out_denials_destroy_and_unscripted(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("old", encoding="utf-8")
    denial = EgressDenial(
        time=datetime(2026, 12, 3, tzinfo=UTC), host="evil.test", port=443, reason="denied"
    )
    step = FakeExecStep(
        result=_ok_result("done"),
        mutate=lambda p: (p / "a.txt").write_text("new", encoding="utf-8"),
        denials=(denial,),
    )
    backend = FakeBackend(script=[step])
    handle = backend.create(_spec(work))
    res = backend.exec(
        handle, ["/bin/agent"], stdin=None, timeout=timedelta(seconds=5), max_output_bytes=1024
    )
    assert res == _ok_result("done")

    out = tmp_path / "copied"
    backend.copy_out(handle, out)
    assert (out / "a.txt").read_text(encoding="utf-8") == "new"
    assert backend.denials(handle) == (denial,)

    backend.destroy(handle)
    backend.destroy(handle)  # idempotent
    assert backend.denials(handle) == (denial,)  # snapshot survives destroy
    with pytest.raises(SandboxError):
        backend.copy_out(handle, tmp_path / "after")

    h2 = backend.create(_spec(work, name="trial-2"))
    with pytest.raises(AssertionError):
        backend.exec(
            h2, ["/bin/agent"], stdin=None, timeout=timedelta(seconds=5), max_output_bytes=1024
        )


def test_contract_passes_for_fake_and_fails_for_broken_backends(tmp_path: Path) -> None:
    def make_good() -> FakeBackend:
        return FakeBackend(
            script=[
                FakeExecStep(
                    result=_ok_result(),
                    mutate=lambda p: (p / "edited.txt").write_text("from-exec", encoding="utf-8"),
                ),
                FakeExecStep(
                    result=_ok_result(),
                    mutate=lambda p: (p / "from_h1.txt").write_text("h1", encoding="utf-8"),
                ),
                FakeExecStep(
                    result=_ok_result(),
                    mutate=lambda p: (p / "from_h2.txt").write_text("h2", encoding="utf-8"),
                ),
            ],
            fail_create_names=frozenset({"fail-create"}),
        )

    check_backend_contract(
        make_good,
        tmp_path / "good",
        active_count=lambda b: getattr(b, "active_handles", 0),
        failing_spec=lambda w: _spec(w, name="fail-create"),
    )

    # 1. Broken: shares work tree between two handles
    shared = tmp_path / "shared"
    shared.mkdir()

    class _SharedTree(FakeBackend):
        name: ClassVar[str] = "broken_shared"

        def create(self, spec: SandboxSpec) -> SandboxHandle:
            return super().create(_spec(shared, name=spec.name))

    with pytest.raises(AssertionError):
        check_backend_contract(
            lambda: _SharedTree(
                script=[
                    FakeExecStep(_ok_result(), mutate=lambda p: (p / "e.txt").write_text("x")),
                    FakeExecStep(_ok_result(), mutate=lambda p: (p / "h1.txt").write_text("1")),
                    FakeExecStep(_ok_result(), mutate=lambda p: (p / "h2.txt").write_text("2")),
                ]
            ),
            tmp_path / "b1",
        )

    # 2. Broken: ignores destroy (copy_out succeeds after destroy)
    class _IgnoresDestroy(FakeBackend):
        name: ClassVar[str] = "broken_destroy"

        def destroy(self, handle: SandboxHandle) -> None:
            return None

    with pytest.raises(AssertionError):
        check_backend_contract(
            lambda: _IgnoresDestroy(
                script=[
                    FakeExecStep(_ok_result(), mutate=lambda p: (p / "e.txt").write_text("x")),
                    FakeExecStep(_ok_result()),
                    FakeExecStep(_ok_result()),
                ]
            ),
            tmp_path / "b2",
        )

    # 3. Broken: grants network on empty egress
    class _GrantsNetwork(FakeBackend):
        name: ClassVar[str] = "broken_net"

        def create(self, spec: SandboxSpec) -> SandboxHandle:
            h = super().create(spec)
            assert isinstance(h, FakeHandle)
            h.vars = {"base_url": "http://127.0.0.1:9999"}
            h.network_enabled = True
            return h

    with pytest.raises(AssertionError):
        check_backend_contract(
            lambda: _GrantsNetwork(
                script=[
                    FakeExecStep(_ok_result(), mutate=lambda p: (p / "e.txt").write_text("x")),
                    FakeExecStep(_ok_result()),
                    FakeExecStep(_ok_result()),
                ]
            ),
            tmp_path / "b3",
        )

    # 4. Broken: failed create leaks a session
    class _LeaksOnFailedCreate(FakeBackend):
        name: ClassVar[str] = "broken_leak"

        def create(self, spec: SandboxSpec) -> SandboxHandle:
            if spec.name == "fail-create":
                self._active.add(spec.name)
                raise SandboxError("boom after allocate")
            return super().create(spec)

    with pytest.raises(AssertionError):
        check_backend_contract(
            lambda: _LeaksOnFailedCreate(
                script=[
                    FakeExecStep(_ok_result(), mutate=lambda p: (p / "e.txt").write_text("x")),
                    FakeExecStep(_ok_result(), mutate=lambda p: (p / "h1.txt").write_text("1")),
                    FakeExecStep(_ok_result(), mutate=lambda p: (p / "h2.txt").write_text("2")),
                ]
            ),
            tmp_path / "b4",
            active_count=lambda b: getattr(b, "active_handles", 0),
            failing_spec=lambda w: _spec(w, name="fail-create"),
        )


def test_sandbox_spec_validation_rejects_bad_image_secret_wildcard_and_cred_hosts(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError):
        _spec(tmp_path, image="python:3.12")
    with pytest.raises(ValueError):
        _spec(tmp_path, image="ubuntu")
    with pytest.raises(ValueError):
        _spec(tmp_path, env={"KEY": "sk-ant-api03-RealSecret1234567890"})
    with pytest.raises(ValueError):
        _spec(tmp_path, egress=(EgressRule(host="*.anthropic.com"),))
    with pytest.raises(ValueError):
        _spec(
            tmp_path,
            egress=(EgressRule(host="api.anthropic.com"),),
            credentials=(CredentialBinding(name="c", env_var="TOK", hosts=()),),
        )
    with pytest.raises(ValueError):
        _spec(
            tmp_path,
            egress=(EgressRule(host="api.anthropic.com"),),
            credentials=(CredentialBinding(name="c", env_var="TOK", hosts=("other.example",)),),
        )


def test_bundle_digest_tracks_bytes_names_exec_bit_and_ignores_mtime(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    (bundle / "bin").mkdir(parents=True)
    script = bundle / "bin" / "run"
    script.write_bytes(b"#!/bin/sh\necho hi\n")
    script.chmod(0o644)

    d0 = bundle_digest(bundle)
    assert d0.startswith("sha256:")
    # Changing mtime leaves digest identical
    os.utime(script, (1_700_000_000, 1_700_000_000))
    assert bundle_digest(bundle) == d0
    # Flipping executable bit changes digest
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    d_exec = bundle_digest(bundle)
    assert d_exec != d0
    # Changing one byte changes digest
    script.write_bytes(b"#!/bin/sh\necho ho\n")
    d_byte = bundle_digest(bundle)
    assert d_byte != d_exec
    # Renaming changes digest
    renamed = bundle / "bin" / "run2"
    script.rename(renamed)
    assert bundle_digest(bundle) != d_byte


def test_unknown_backend_name_raises_config_error() -> None:
    config = EvalConfig(
        schema_version=1,
        catalog="file:///nowhere",
        workdir="/nowhere",
        budget=BudgetSpec(max_trials=1, max_wall_hours=1),
        harnesses=(),
        arms=(),
    )
    with pytest.raises(ConfigError) as exc_info:
        backend_for("unknown_sandbox_backend", config)
    assert any("unknown_sandbox_backend" in p for p in exc_info.value.problems)
