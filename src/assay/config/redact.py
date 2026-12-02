"""Keeping a pasted credential out of an error message."""

from __future__ import annotations

from collections.abc import Iterable

# Well-known credential prefixes: a value starting with one is a secret, not a name.
_TOKEN_PREFIXES = ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "glpat-", "sk-", "xox")


def looks_like_credential(text: str) -> bool:
    """True for text that is more plausibly a pasted credential than a reference name."""
    mixed_case = (
        any(c.islower() for c in text)
        and any(c.isupper() for c in text)
        and any(c.isdigit() for c in text)
    )
    return text.lower().startswith(_TOKEN_PREFIXES) or (len(text) >= 20 and mixed_case)


def shown(value: str) -> str:
    """Quote a value for a message, unless it looks like a credential."""
    return repr(value) if not looks_like_credential(value) else "str"


def scrub(text: str, secrets: Iterable[str]) -> str:
    """Replace each known secret value in ``text`` with ``***``."""
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        text = text.replace(secret, "***")
    return text
