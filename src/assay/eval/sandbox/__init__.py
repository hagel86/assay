"""SandboxBackend protocol, types, bundle digest, and registry (EV6a)."""

from __future__ import annotations

from assay.eval.sandbox.base import (
    BackendUnsupported,
    CredentialBinding,
    EgressDenial,
    EgressRule,
    ExecResult,
    SandboxBackend,
    SandboxError,
    SandboxHandle,
    SandboxLimits,
    SandboxSpec,
    UsageMeter,
    bundle_digest,
    check_backend_contract,
)
from assay.eval.sandbox.registry import backend_for, register_backend

__all__ = [
    "BackendUnsupported",
    "CredentialBinding",
    "EgressDenial",
    "EgressRule",
    "ExecResult",
    "SandboxBackend",
    "SandboxError",
    "SandboxHandle",
    "SandboxLimits",
    "SandboxSpec",
    "UsageMeter",
    "backend_for",
    "bundle_digest",
    "check_backend_contract",
    "register_backend",
]
